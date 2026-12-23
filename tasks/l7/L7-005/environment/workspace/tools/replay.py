#!/usr/bin/env python3
"""Replay spool events through notifyrelay ingest + deliver using a local outbox."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from notifyrelay import service
from notifyrelay.config import load_config


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay a spool through notifyrelay")
    parser.add_argument("--spool", required=True, help="spool file or directory")
    parser.add_argument("--db", required=True, help="SQLite queue path")
    parser.add_argument("--config", default=None, help="base JSON config path")
    parser.add_argument("--outbox", default=None, help="override transport outbox path")
    parser.add_argument("--log-file", default=None, help="override log path")
    parser.add_argument("--audit-file", default=None, help="override audit path")
    parser.add_argument("--token", default=None, help="override transport token")
    parser.add_argument("--repeat", type=int, default=1, help="number of replay passes")
    args = parser.parse_args()

    cfg = load_config(args.config)
    cfg["db_path"] = args.db
    if args.outbox:
        cfg["transport"]["outbox_path"] = args.outbox
    if args.log_file:
        cfg["log_file"] = args.log_file
    if args.audit_file:
        cfg["audit_file"] = args.audit_file
    if args.token is not None:
        cfg["transport"]["token"] = args.token

    results = []
    for index in range(max(1, args.repeat)):
        accepted = service.ingest(cfg, args.spool)
        delivered = service.deliver(cfg)
        results.append({"pass": index + 1, "accepted": accepted, "result": delivered})
    print(json.dumps({"passes": results}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
