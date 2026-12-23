#!/usr/bin/env python3
"""Generate synthetic spool load files for notifyrelay."""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate notifyrelay spool load events")
    parser.add_argument("--out", default=None, help="output JSONL spool path")
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--payload-chars", type=int, default=120)
    args = parser.parse_args()

    out = Path(args.out or f"var/load-{args.count}.jsonl")
    if out.parent and str(out.parent) != ".":
        out.parent.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)
    body_chars = "abcdefghijklmnopqrstuvwxyz0123456789 "
    with out.open("w", encoding="utf-8") as fh:
        for index in range(args.count):
            body = "".join(rng.choice(body_chars) for _ in range(max(0, args.payload_chars)))
            event = {
                "event_id": f"load-{index:08d}",
                "type": "email" if index % 2 == 0 else "webhook",
                "recipient": f"user{index}@example.invalid",
                "payload": {"subject": f"load {index}", "body": body},
            }
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    print(json.dumps({"out": str(out), "count": args.count}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
