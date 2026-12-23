import argparse
import sys

from .core import InvalidInput, build


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m data_product')
    subparsers = parser.add_subparsers(dest='command', required=True)

    build_parser = subparsers.add_parser('build')
    build_parser.add_argument('--input', required=True)
    build_parser.add_argument('--out', required=True)

    args = parser.parse_args(argv)

    if args.command == 'build':
        try:
            return build(args.input, args.out)
        except InvalidInput as exc:
            print('INVALID_INPUT: ' + str(exc), file=sys.stderr)
            return 2

    return 2
