from __future__ import annotations

import argparse
import json
import sys

from . import config
from .bench import run_bench
from .server import create_server
from .service import CatalogService


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m catalogd")
    sub = parser.add_subparsers(dest="command", required=True)
    serve_parser = sub.add_parser("serve", help="run the catalog HTTP service")
    serve_parser.add_argument("--data", default="data/catalog.json")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8765)
    bench_parser = sub.add_parser("bench", help="run the fixed benchmark profile")
    bench_parser.add_argument("--data", default="data/catalog.json")
    bench_parser.add_argument("--profile", default=config.BENCH_PROFILE)
    args = parser.parse_args(argv)
    if args.command == "serve":
        service = CatalogService(args.data)
        server = create_server(service, host=args.host, port=args.port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0
    if args.profile != config.BENCH_PROFILE:
        print(f"unsupported profile: {args.profile}", file=sys.stderr)
        return 2
    result = run_bench(args.data, profile=args.profile)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    return 0
