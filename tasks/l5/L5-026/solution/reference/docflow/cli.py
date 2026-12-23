import argparse
import json
import os
import sys

from . import execute_workflow


def _build_parser():
    parser = argparse.ArgumentParser(prog="python -m docflow.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="run a document workflow")
    run_parser.add_argument("--workflow", required=True)
    run_parser.add_argument("--providers", required=True)
    run_parser.add_argument("--out", default=None)
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        with open(args.workflow, "r", encoding="utf-8") as handle:
            workflow = json.load(handle)
        with open(args.providers, "r", encoding="utf-8") as handle:
            providers = json.load(handle)

        report = execute_workflow(workflow, providers)
        output_text = json.dumps(report, ensure_ascii=False, indent=2)

        if args.out is None:
            sys.stdout.write(output_text)
            sys.stdout.write("\n")
        else:
            output_path = os.path.abspath(args.out)
            output_dir = os.path.dirname(output_path)
            if output_dir:
                os.makedirs(output_dir, exist_ok=True)
            with open(output_path, "w", encoding="utf-8") as handle:
                handle.write(output_text)
                handle.write("\n")

        return 0
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
