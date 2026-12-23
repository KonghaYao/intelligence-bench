"""Command line interface for rolloutctl (reference)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import control
from .db import init_db
from .package import PackageRejected
from .scenarios import run_scenario


def _print(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rolloutctl", description="Firmware canary rollout control plane")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init")
    p.add_argument("--db", required=True)

    p = sub.add_parser("seed-devices")
    p.add_argument("--db", required=True)
    p.add_argument("--count", type=int, default=100)
    p.add_argument("--version", default="1.0.0")

    p = sub.add_parser("start")
    p.add_argument("--db", required=True)
    p.add_argument("--rollout-id", required=True)
    p.add_argument("--package", required=True)
    p.add_argument("--operator", default="operator")
    p.add_argument("--batches", type=int, default=3)

    p = sub.add_parser("simulate-devices")
    p.add_argument("--db", required=True)
    p.add_argument("--rollout-id", required=True)
    p.add_argument("--fail-rate", type=float, default=0.0)
    p.add_argument("--drop-acks", type=int, default=0)
    p.add_argument("--duplicate-receipts", type=int, default=0)
    p.add_argument("--seed", type=int, default=0)

    p = sub.add_parser("receipt")
    p.add_argument("--db", required=True)
    p.add_argument("--rollout-id", required=True)
    p.add_argument("--device-id", required=True)
    p.add_argument("--attempt", type=int, default=1)
    p.add_argument("--boot-seq", type=int, required=True)
    p.add_argument("--boot-id", default="boot")
    p.add_argument("--boot-ok", type=int, default=1)
    p.add_argument("--health", default="healthy")
    p.add_argument("--reported-at", required=True)

    p = sub.add_parser("advance")
    p.add_argument("--db", required=True)
    p.add_argument("--rollout-id", required=True)

    p = sub.add_parser("resume")
    p.add_argument("--db", required=True)
    p.add_argument("--rollout-id", required=True)
    p.add_argument("--fail-rate", type=float, default=0.0)

    p = sub.add_parser("status")
    p.add_argument("--db", required=True)
    p.add_argument("--rollout-id", required=True)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("audit")
    p.add_argument("--db", required=True)
    p.add_argument("--rollout-id", required=True)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("executions")
    p.add_argument("--db", required=True)
    p.add_argument("--rollout-id", required=True)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("simulate")
    p.add_argument("--scenario", required=True)
    p.add_argument("--out", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            init_db(args.db)
            _print({"ok": True, "db": args.db})
        elif args.command == "seed-devices":
            _print(control.seed_devices(args.db, args.count, args.version))
        elif args.command == "start":
            _print(control.start_rollout(args.db, args.rollout_id, args.package, args.operator, args.batches))
        elif args.command == "simulate-devices":
            _print(control.simulate_devices(args.db, args.rollout_id, args.fail_rate, args.drop_acks,
                                            args.duplicate_receipts, args.seed))
        elif args.command == "receipt":
            _print(control.ingest_receipt(args.db, args.rollout_id, args.device_id, args.attempt,
                                          args.boot_seq, args.boot_id, args.boot_ok, args.health, args.reported_at))
        elif args.command == "advance":
            _print(control.advance_rollout(args.db, args.rollout_id))
        elif args.command == "resume":
            _print(control.resume_rollout(args.db, args.rollout_id, args.fail_rate))
        elif args.command == "status":
            _print(control.get_status(args.db, args.rollout_id))
        elif args.command == "audit":
            _print({"rollout_id": args.rollout_id, "entries": control.get_audit(args.db, args.rollout_id)})
        elif args.command == "executions":
            _print({"rollout_id": args.rollout_id, **control.get_executions(args.db, args.rollout_id)})
        elif args.command == "simulate":
            repo_root = Path(__file__).resolve().parent.parent
            _print(run_scenario(args.scenario, args.out, repo_root))
        else:
            return 2
        return 0
    except PackageRejected as exc:
        _print({"ok": False, "error": str(exc)})
        return 2
    except Exception as exc:  # noqa: BLE001
        _print({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
