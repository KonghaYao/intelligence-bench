from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

from buildplane.adapters.clock import FileClock, FixedClock, SystemClock
from buildplane.api import BuildPlaneAPI
from buildplane.architecture import check_architecture, format_report
from buildplane.config import resolve_config
from buildplane.coordinator import Coordinator
from buildplane.domain.core import BuildPlaneError
from buildplane.gc import GCCollector
from buildplane.observability import EventLogger
from buildplane.queue import SQLiteQueue
from buildplane.scheduler import load_plugin
from buildplane.store import (
    SQLiteDatabase,
    SQLiteObjectStore,
    SQLiteQueueReferenceQuery,
    SQLiteTaskStore,
)
from buildplane.store.migrations import (
    create_version,
    ensure_runtime_schema,
    migrate_database,
)


class Runtime:
    def __init__(self, cfg: Dict[str, Any]) -> None:
        self.cfg = cfg
        self.db = SQLiteDatabase(cfg["db_path"])
        ensure_runtime_schema(self.db)
        self.task_store = SQLiteTaskStore(self.db)
        self.object_store = SQLiteObjectStore(self.db, cfg["objects_dir"])
        self.queue = SQLiteQueue(self.db)
        self.references = SQLiteQueueReferenceQuery(self.db)
        if cfg.get("fixed_now") is not None:
            self.clock = FixedClock(cfg["fixed_now"])
        elif cfg.get("clock_file"):
            self.clock = FileClock(cfg["clock_file"])
        else:
            self.clock = SystemClock()
        scheduler = load_plugin(cfg["scheduler"])
        if str(cfg.get("eviction") or "").lower() in ("largest", "by_size", "size", "largest_first") and str(cfg.get("scheduler") or "fifo").lower() == "fifo":
            scheduler = load_plugin("buildplane.plugins.sched_largest:LargestTaskScheduler")
        eviction = load_plugin(cfg["eviction"])
        events = EventLogger(bool(cfg.get("log_events")))
        self.coordinator = Coordinator(
            self.task_store,
            self.object_store,
            self.queue,
            self.clock,
            scheduler,
            events,
        )
        self.collector = GCCollector(
            self.references,
            self.object_store,
            self.clock,
            eviction,
            events,
        )
        self.api = BuildPlaneAPI(
            self.coordinator,
            self.collector,
            self.object_store,
            self.clock,
            default_fault=cfg.get("fault_injection"),
        )

    def close(self) -> None:
        self.db.close()


def _add_common(parser: argparse.ArgumentParser, suppress: bool = False) -> None:
    kwargs = {"default": argparse.SUPPRESS} if suppress else {"default": None}
    parser.add_argument("--config", **kwargs)
    parser.add_argument("--db", **kwargs)
    parser.add_argument("--objects", **kwargs)
    parser.add_argument("--clock-file", dest="clock_file", **kwargs)
    parser.add_argument("--now", dest="now", type=float, default=kwargs.get("default"), help="simulated current time")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="buildplane")
    _add_common(parser, suppress=False)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check-architecture")
    _add_common(p, suppress=True)

    p = sub.add_parser("submit")
    _add_common(p, suppress=True)
    p.add_argument("task_command", nargs="?")
    p.add_argument("--command", dest="command_opt")
    p.add_argument("--payload", default="")
    p.add_argument("--ref", action="append", default=[])
    p.add_argument("--input-file", action="append", default=[])
    p.add_argument("--input-content", action="append", default=[])

    p = sub.add_parser("status")
    _add_common(p, suppress=True)
    p.add_argument("task_id", nargs="?")

    p = sub.add_parser("worker")
    _add_common(p, suppress=True)
    p.add_argument("--name", default="worker")
    p.add_argument("--ttl", type=float, default=None)
    p.add_argument("--once", action="store_true")
    p.add_argument("--loop", action="store_true")
    p.add_argument("--interval", type=float, default=0.1)
    p.add_argument("--fault", default=None)

    lease_parser = sub.add_parser("lease")
    _add_common(lease_parser, suppress=True)
    lease_sub = lease_parser.add_subparsers(dest="lease_action", required=True)

    lp = lease_sub.add_parser("acquire")
    _add_common(lp, suppress=True)
    lp.add_argument("--worker", default="worker")
    lp.add_argument("--ttl", type=float, default=None)

    lp = lease_sub.add_parser("start")
    _add_common(lp, suppress=True)
    lp.add_argument("--task", dest="task_id", required=True)
    lp.add_argument("--epoch", type=int, required=True)
    lp.add_argument("--worker", required=True)

    lp = lease_sub.add_parser("renew")
    _add_common(lp, suppress=True)
    lp.add_argument("--task", dest="task_id", required=True)
    lp.add_argument("--epoch", type=int, required=True)
    lp.add_argument("--worker", required=True)
    lp.add_argument("--ttl", type=float, default=None)

    lp = lease_sub.add_parser("release")
    _add_common(lp, suppress=True)
    lp.add_argument("--task", dest="task_id", required=True)
    lp.add_argument("--epoch", type=int, required=True)
    lp.add_argument("--worker", required=True)

    lp = lease_sub.add_parser("complete")
    _add_common(lp, suppress=True)
    lp.add_argument("--task", dest="task_id", required=True)
    lp.add_argument("--epoch", type=int, required=True)
    lp.add_argument("--worker", required=True)
    lp.add_argument("--result-hash", default=None)
    lp.add_argument("--content", default=None)
    lp.add_argument("--file", default=None)

    lp = lease_sub.add_parser("list")
    _add_common(lp, suppress=True)

    p = sub.add_parser("recover")
    _add_common(p, suppress=True)

    p = sub.add_parser("gc")
    _add_common(p, suppress=True)
    p.add_argument("--retention", type=float, default=None)
    p.add_argument("--quota-bytes", type=int, default=None)
    p.add_argument("--limit", dest="limit", type=int, default=None)
    p.add_argument("--max-delete", dest="limit", type=int, default=None)

    p = sub.add_parser("migrate")
    _add_common(p, suppress=True)

    p = sub.add_parser("init")
    _add_common(p, suppress=True)
    p.add_argument("--schema-version", type=int, choices=(1, 2), default=2)

    object_parser = sub.add_parser("object")
    _add_common(object_parser, suppress=True)
    object_sub = object_parser.add_subparsers(dest="object_action", required=True)

    op = object_sub.add_parser("put")
    _add_common(op, suppress=True)
    op.add_argument("content_pos", nargs="?")
    op.add_argument("--content", dest="content_opt", default=None)
    op.add_argument("--file", default=None)

    op = object_sub.add_parser("list")
    _add_common(op, suppress=True)

    op = object_sub.add_parser("stat")
    _add_common(op, suppress=True)
    op.add_argument("object_hash")

    op = object_sub.add_parser("get")
    _add_common(op, suppress=True)
    op.add_argument("object_hash")
    op.add_argument("--output", default=None)

    clock_parser = sub.add_parser("clock")
    _add_common(clock_parser, suppress=True)
    clock_sub = clock_parser.add_subparsers(dest="clock_action", required=True)

    cp = clock_sub.add_parser("show")
    _add_common(cp, suppress=True)

    cp = clock_sub.add_parser("advance")
    _add_common(cp, suppress=True)
    cp.add_argument("seconds", type=float)

    cp = clock_sub.add_parser("set")
    _add_common(cp, suppress=True)
    cp.add_argument("timestamp", type=float)

    return parser


def _out(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def main(argv: Optional[list] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "check-architecture":
        report = check_architecture()
        print(format_report(report))
        return 0 if not report.cycles and not report.violations else 1

    try:
        cfg = resolve_config(vars(args))

        if args.command == "clock":
            if not cfg.get("clock_file"):
                _err("clock command requires --clock-file or config clock_file")
                return 2
            clock = FileClock(cfg["clock_file"])
            if args.clock_action == "show":
                _out({"now": clock.now()})
            elif args.clock_action == "advance":
                _out({"now": clock.advance(args.seconds)})
            elif args.clock_action == "set":
                _out({"now": clock.set(args.timestamp)})
            return 0

        if args.command == "init":
            db = SQLiteDatabase(cfg["db_path"])
            try:
                version = create_version(db, args.schema_version)
            finally:
                db.close()
            _out({"schema_version": version})
            return 0

        if args.command == "migrate":
            db = SQLiteDatabase(cfg["db_path"])
            try:
                result = migrate_database(db)
            finally:
                db.close()
            _out(result)
            return 0

        runtime = Runtime(cfg)
        try:
            api = runtime.api
            if args.command == "submit":
                command = args.command_opt or args.task_command
                if not command:
                    _err("submit requires a command")
                    return 2
                refs = list(args.ref or [])
                for file_name in args.input_file or []:
                    data = Path(file_name).read_bytes()
                    refs.append(api.put_object(data)["hash"])
                for content in args.input_content or []:
                    refs.append(api.put_object(str(content).encode("utf-8"))["hash"])
                task = api.submit(command, args.payload, refs)
                output_bytes = (args.payload if args.payload else command).encode("utf-8")
                task["expected_output_hash"] = hashlib.sha256(output_bytes).hexdigest()
                _out(task)
                return 0

            if args.command == "status":
                if args.task_id:
                    _out(api.status(args.task_id))
                else:
                    _out(api.list_tasks())
                return 0

            if args.command == "worker":
                ttl = args.ttl if args.ttl is not None else float(cfg["lease_ttl"])
                if args.loop:
                    while True:
                        result = api.run_worker_once(args.name, ttl, args.fault)
                        _out(result)
                        if result.get("status") == "crashed":
                            return 70
                        if result.get("status") == "idle":
                            time.sleep(max(0.01, args.interval))
                else:
                    result = api.run_worker_once(args.name, ttl, args.fault)
                    _out(result)
                    return 70 if result.get("status") == "crashed" else 0

            if args.command == "lease":
                ttl = getattr(args, "ttl", None)
                ttl_value = ttl if ttl is not None else float(cfg["lease_ttl"])
                action = args.lease_action
                if action == "acquire":
                    task = api.claim(args.worker, ttl_value)
                    _out(task if task else {"status": "idle"})
                    return 0
                if action == "start":
                    _out(api.lease_start(args.task_id, args.epoch, args.worker))
                    return 0
                if action == "renew":
                    _out(api.lease_renew(args.task_id, args.epoch, args.worker, ttl_value))
                    return 0
                if action == "release":
                    _out(api.lease_release(args.task_id, args.epoch, args.worker))
                    return 0
                if action == "complete":
                    result_hash = args.result_hash
                    result_data = None
                    if result_hash is None:
                        if args.file:
                            result_data = Path(args.file).read_bytes()
                        elif args.content is not None:
                            result_data = args.content.encode("utf-8")
                    _out(
                        api.lease_complete(
                            args.task_id,
                            args.epoch,
                            args.worker,
                            result_hash=result_hash,
                            result_data=result_data,
                        )
                    )
                    return 0
                if action == "list":
                    _out(api.active_leases())
                    return 0

            if args.command == "recover":
                _out(api.recover())
                return 0

            if args.command == "gc":
                retention = args.retention if args.retention is not None else float(cfg["retention_seconds"])
                quota = args.quota_bytes if args.quota_bytes is not None else cfg.get("object_quota_bytes")
                _out(api.gc(retention, quota, max_delete=getattr(args, "limit", None)))
                return 0

            if args.command == "object":
                action = args.object_action
                if action == "put":
                    if args.file:
                        data = Path(args.file).read_bytes()
                    elif args.content_opt is not None:
                        data = args.content_opt.encode("utf-8")
                    elif args.content_pos is not None:
                        data = args.content_pos.encode("utf-8")
                    else:
                        _err("object put requires content or --file")
                        return 2
                    _out(api.put_object(data))
                    return 0
                if action == "list":
                    _out(api.list_objects())
                    return 0
                if action == "stat":
                    _out(api.stat_object(args.object_hash))
                    return 0
                if action == "get":
                    data = api.get_object(args.object_hash)
                    if args.output:
                        Path(args.output).write_bytes(data)
                        _out({"written": args.output, "size": len(data)})
                    else:
                        sys.stdout.buffer.write(data)
                    return 0

            _err("unknown command")
            return 2
        finally:
            runtime.close()
    except (BuildPlaneError, ValueError, RuntimeError, OSError) as exc:
        _err(f"error: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
