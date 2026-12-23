import argparse
import json
import sys

from . import plan


def _load_json_list(path: str) -> list:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError(f"{path}: JSON root must be a list")
    return data


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ci-dispatcher")
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan", help="create a shard dispatch plan")
    plan_parser.add_argument("--runners", required=True, help="runner JSON file")
    plan_parser.add_argument("--jobs", required=True, help="job JSON file")
    plan_parser.add_argument("--out", default=None, help="output JSON file")
    return parser


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command != "plan":
        parser.error("unknown command")

    try:
        runners = _load_json_list(args.runners)
        jobs = _load_json_list(args.jobs)
        result = plan(runners, jobs)
        payload = json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n"
        if args.out is not None:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(payload)
        else:
            sys.stdout.write(payload)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
