"""Command line interface for docsearch."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .index import build_index, search_index, stats


def _repo_from_cwd() -> Path:
    return Path.cwd()


def cmd_build(args: argparse.Namespace) -> int:
    repo = Path(args.repo)
    result = build_index(repo, corpus=args.corpus, db=args.db, acl=args.acl)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"indexed {result['documents']} documents into {result['db']}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    repo = Path(args.repo)
    result = search_index(
        repo,
        args.query,
        user=args.user,
        limit=args.limit,
        db=args.db,
        acl=args.acl,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"{result['total']} result(s) for user {result['user']}")
        for item in result["results"]:
            print(f"- {item['path']}: {item['title']} ({item['score']})")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    repo = Path(args.repo)
    result = stats(repo, db=args.db)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(f"documents: {result['documents']}, terms: {result['terms']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="docsearch", description="Local Markdown search")
    parser.add_argument("--repo", default=".", help="repository root (default: cwd)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="build the index")
    p_build.add_argument("--corpus", default=None)
    p_build.add_argument("--db", default=None)
    p_build.add_argument("--acl", default=None)
    p_build.add_argument("--json", action="store_true")
    p_build.set_defaults(func=cmd_build)

    p_search = sub.add_parser("search", help="search the index")
    p_search.add_argument("query")
    p_search.add_argument("--user", default="anonymous")
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--db", default=None)
    p_search.add_argument("--acl", default=None)
    p_search.add_argument("--json", action="store_true")
    p_search.set_defaults(func=cmd_search)

    p_stats = sub.add_parser("stats", help="show index statistics")
    p_stats.add_argument("--db", default=None)
    p_stats.add_argument("--json", action="store_true")
    p_stats.set_defaults(func=cmd_stats)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:  # noqa: BLE001
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
