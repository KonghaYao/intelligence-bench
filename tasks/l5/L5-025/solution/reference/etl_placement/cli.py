'''Command line interface for etl_placement.'''
from __future__ import annotations
import argparse
import json
import sys
from . import plan


def _load_json(path):
    with open(path, 'r', encoding='utf-8') as handle:
        return json.load(handle)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m etl_placement.cli')
    subparsers = parser.add_subparsers(dest='command', required=True)
    plan_parser = subparsers.add_parser('plan')
    plan_parser.add_argument('--datasets', required=True)
    plan_parser.add_argument('--resources', required=True)
    plan_parser.add_argument('--jobs', required=True)
    plan_parser.add_argument('--out')
    args = parser.parse_args(argv)

    try:
        datasets = _load_json(args.datasets)
        resources = _load_json(args.resources)
        jobs = _load_json(args.jobs)
        result = plan(datasets, resources, jobs)
        rendered = json.dumps(result, ensure_ascii=False, indent=2)
        if args.out:
            with open(args.out, 'w', encoding='utf-8') as handle:
                print(rendered, file=handle)
        else:
            print(rendered)
    except (OSError, ValueError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
