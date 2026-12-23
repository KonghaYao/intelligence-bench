import argparse
import json
import sys

from .engine import Engine
from .util import StoreError


def _print_json(obj):
    sys.stdout.write(
        json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n"
    )
    sys.stdout.flush()


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m segstore")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("put")
    p.add_argument("--dir", required=True)
    p.add_argument("--key", required=True)
    p.add_argument("--value", required=True)

    p = sub.add_parser("get")
    p.add_argument("--dir", required=True)
    p.add_argument("--key", required=True)

    p = sub.add_parser("stats")
    p.add_argument("--dir", required=True)
    p.add_argument("--json", action="store_true", dest="as_json")

    p = sub.add_parser("verify")
    p.add_argument("--dir", required=True)
    p.add_argument("--json", action="store_true", dest="as_json")

    p = sub.add_parser("recover")
    p.add_argument("--dir", required=True)

    p = sub.add_parser("repair")
    p.add_argument("--dir", required=True)
    p.add_argument("--replica", default=None)

    p = sub.add_parser("compact")
    p.add_argument("--dir", required=True)

    p = sub.add_parser("migrate")
    p.add_argument("--dir", required=True)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    engine = Engine(args.dir)
    try:
        if args.command == "put":
            result = engine.put(args.key, args.value)
            _print_json(result)
            return 0

        if args.command == "get":
            value = engine.get(args.key)
            sys.stdout.write(value + "\n")
            sys.stdout.flush()
            return 0

        if args.command == "stats":
            result = engine.stats()
            if args.as_json:
                _print_json(result)
            else:
                _print_json(result)
            return 0

        if args.command == "verify":
            result = engine.verify()
            _print_json(result)
            return 0 if result.get("ok") else 1

        if args.command == "recover":
            result = engine.recover()
            _print_json(result)
            return 0 if result.get("ok") else 1

        if args.command == "repair":
            result = engine.repair(replica=args.replica)
            _print_json(result)
            return 0 if result.get("ok") else 1

        if args.command == "compact":
            result = engine.compact()
            _print_json(result)
            return 0

        if args.command == "migrate":
            result = engine.migrate()
            _print_json(result)
            return 0

        parser.error("unknown command")
        return 2
    except StoreError as exc:
        _print_json({"ok": False, "error": str(exc)})
        return 1
    except Exception as exc:
        _print_json({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})
        return 1
