"""Fault-injection command line helpers used by tests and experiments."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .device_sim import make_tampered_package


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="rolloutctl fault injection helpers")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("tamper-package")
    p.add_argument("--src", required=True)
    p.add_argument("--dest", required=True)
    p.add_argument("--mode", choices=["sha", "signature"], default="sha")
    args = parser.parse_args(argv)
    if args.cmd == "tamper-package":
        dest = make_tampered_package(args.src, args.dest, args.mode)
        print(json.dumps({"tampered_package": str(dest), "mode": args.mode}))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
