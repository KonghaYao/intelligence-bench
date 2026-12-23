from __future__ import annotations

import argparse
import sys
from typing import Sequence

from .builder import InputError, build_project


def _make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m change_bundle')
    subparsers = parser.add_subparsers(dest='command', required=True)

    build = subparsers.add_parser('build', help='build a delivery candidate')
    build.add_argument('--input', required=True, help='changes directory')
    build.add_argument('--coordination', required=True, help='coordination JSON file')
    build.add_argument('--out', required=True, help='delivery output directory')
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _make_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == 'build':
            return build_project(args.input, args.coordination, args.out)
    except InputError as exc:
        sys.stderr.write(f'INVALID_INPUT: {exc}\n')
        return 2

    return 2
