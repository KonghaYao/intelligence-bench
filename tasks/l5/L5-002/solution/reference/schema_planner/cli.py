import argparse
import json
import os
import sys
import tempfile

from .errors import DomainError
from .planner import plan_request


def _write_json(path, payload):
    target = os.path.abspath(path)
    directory = os.path.dirname(target) or '.'
    fd, temp_path = tempfile.mkstemp(
        prefix='.schema_planner_', suffix='.tmp', dir=directory, text=True
    )
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
        os.replace(temp_path, target)
    except OSError:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(prog='schema_planner')
    subparsers = parser.add_subparsers(dest='command')
    subparsers.required = True
    plan_parser = subparsers.add_parser('plan')
    plan_parser.add_argument('--request', required=True)
    plan_parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)

    try:
        try:
            with open(args.request, 'r', encoding='utf-8') as handle:
                request = json.load(handle)
        except (OSError, UnicodeError, ValueError) as exc:
            raise DomainError('INVALID_REQUEST', 'cannot parse request: ' + str(exc))

        output = plan_request(request)

        try:
            _write_json(args.out, output)
        except OSError as exc:
            raise DomainError('IO_ERROR', 'cannot write output: ' + str(exc))

        return 0
    except DomainError as exc:
        sys.stderr.write(exc.code + ': ' + exc.message + '\n')
        return 2
