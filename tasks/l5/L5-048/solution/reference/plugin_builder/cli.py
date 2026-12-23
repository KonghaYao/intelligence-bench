import argparse

from .core import build_command, verify_command


def _build_parser():
    parser = argparse.ArgumentParser(prog="python -m plugin_builder")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser = subparsers.add_parser("build")
    build_parser.add_argument("--src", required=True)
    build_parser.add_argument("--host", required=True)
    build_parser.add_argument("--out", required=True)

    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("--dist", required=True)
    verify_parser.add_argument("--report", default="verify-report.json")

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "build":
        return build_command(args.src, args.host, args.out)
    if args.command == "verify":
        return verify_command(args.dist, args.report)
    return 2
