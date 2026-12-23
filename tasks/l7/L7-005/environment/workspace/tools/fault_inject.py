#!/usr/bin/env python3
"""Fault injection harness for notifyrelay delivery paths."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from notifyrelay import service
from notifyrelay.config import load_config


class FaultTransport:
    def __init__(self, mode: str, outbox: str, state_file: str, sleep_seconds: float):
        self.mode = mode
        self.outbox = Path(outbox)
        self.state_file = Path(state_file)
        self.sleep_seconds = sleep_seconds

    def _used(self) -> bool:
        return self.state_file.exists()

    def _mark_used(self) -> None:
        if self.state_file.parent and str(self.state_file.parent) != ".":
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text("used\n", encoding="utf-8")

    def _record(self, event: dict, idempotency_key=None) -> None:
        if self.outbox.parent and str(self.outbox.parent) != ".":
            self.outbox.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "event_id": event.get("event_id"),
            "type": event.get("type"),
            "recipient": event.get("recipient"),
            "payload": event.get("payload", {}),
            "idempotency_key": idempotency_key,
        }
        with self.outbox.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

    def send(self, event: dict, idempotency_key=None) -> None:
        if self.mode == "always-fail":
            raise RuntimeError("injected downstream failure")
        if self.mode == "timeout":
            time.sleep(self.sleep_seconds)
            self._record(event, idempotency_key)
            return
        if self.mode == "fail-once" and not self._used():
            self._mark_used()
            raise RuntimeError("injected one-shot failure")
        if self.mode == "crash-before-send" and not self._used():
            self._mark_used()
            os._exit(91)
        if self.mode == "crash-after-send" and not self._used():
            self._record(event, idempotency_key)
            self._mark_used()
            os._exit(92)
        self._record(event, idempotency_key)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run notifyrelay with an injected transport fault")
    parser.add_argument(
        "--mode",
        choices=["crash-before-send", "crash-after-send", "always-fail", "timeout", "fail-once"],
        required=True,
    )
    parser.add_argument("--db", required=True)
    parser.add_argument("--spool", required=True)
    parser.add_argument("--config", default=None)
    parser.add_argument("--outbox", default="var/fault-outbox.jsonl")
    parser.add_argument("--state-file", default="var/fault-state.txt")
    parser.add_argument("--sleep-seconds", type=float, default=30.0)
    parser.add_argument("--log-file", default="var/fault.log")
    parser.add_argument("--audit-file", default="var/fault-audit.jsonl")
    args = parser.parse_args()

    cfg = load_config(args.config)
    cfg["db_path"] = args.db
    cfg["log_file"] = args.log_file
    cfg["audit_file"] = args.audit_file
    fault = FaultTransport(args.mode, args.outbox, args.state_file, args.sleep_seconds)
    accepted = service.ingest(cfg, args.spool)
    result = service.deliver(cfg, transport=fault)
    print(json.dumps({"accepted": accepted, "result": result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
