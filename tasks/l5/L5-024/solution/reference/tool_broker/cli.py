import argparse
import json
import sys

from . import dispatch


def _read_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _extract(data, key):
    if isinstance(data, dict) and key in data:
        return data[key]
    return data


def _build_parser():
    parser = argparse.ArgumentParser(prog="python -m tool_broker.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)

    dispatch_parser = subparsers.add_parser("dispatch")
    dispatch_parser.add_argument("--tools", required=True)
    dispatch_parser.add_argument("--requests", required=True)
    dispatch_parser.add_argument("--budget-cents", type=int, default=None)
    dispatch_parser.add_argument("--out", default=None)

    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        tools_data = _extract(_read_json(args.tools), "tools")
        requests_data = _extract(_read_json(args.requests), "requests")
        result = dispatch(
            requests_data,
            tools_data,
            budget_cents=args.budget_cents,
        )
        serialized = json.dumps(result, ensure_ascii=False, indent=2)

        if args.out:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.write("\n")
        else:
            print(serialized)
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
