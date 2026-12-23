"""CLI entry point for ``python -m ticket_router``."""

from __future__ import annotations

import json
import sys

from . import TicketRouter


def main() -> int:
    raw = ""
    if not sys.stdin.isatty():
        raw = sys.stdin.read().strip()

    if raw:
        try:
            config = json.loads(raw)
        except (TypeError, ValueError):
            print(json.dumps({"error": "invalid_config_json"}, ensure_ascii=False))
            return 1
    else:
        config = {
            "max_dispatch_attempts": 3,
            "agents": [],
            "tickets": [],
        }

    router = TicketRouter(config)
    print(
        json.dumps(
            router.snapshot(),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
