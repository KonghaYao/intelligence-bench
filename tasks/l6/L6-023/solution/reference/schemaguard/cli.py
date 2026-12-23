import argparse
import json
import sys
from typing import Any, Dict

from .diagnostics import build_report
from .doctor import doctor_command
from .restore import restore_command
from .runner import apply_command, migrate_state_command, recover_command


def _print_json(obj: Dict[str, Any], pretty: bool = False) -> None:
    if pretty:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(obj, ensure_ascii=False, separators=(',', ':')))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='schemaguard')
    sub = parser.add_subparsers(dest='command', required=True)

    check = sub.add_parser('check')
    check.add_argument('--db', required=True)
    check.add_argument('--migrations', required=True)
    check.add_argument('--json', action='store_true', dest='json_output')

    apply = sub.add_parser('apply')
    apply.add_argument('--db', required=True)
    apply.add_argument('--migrations', required=True)
    apply.add_argument('--verify-cmd', default=None)

    recover = sub.add_parser('recover')
    recover.add_argument('--db', required=True)
    recover.add_argument('--migrations', required=True)
    recover.add_argument('--verify-cmd', default=None)

    doctor = sub.add_parser('doctor')
    doctor.add_argument('--db', required=True)
    doctor.add_argument('--migrations', required=True)
    doctor.add_argument('--repair', action='store_true')
    doctor.add_argument('--verify-cmd', default=None)

    restore = sub.add_parser('restore')
    restore.add_argument('--db', required=True)
    restore.add_argument('--migrations', required=True)
    restore.add_argument('--snapshot', required=True)

    migrate_state = sub.add_parser('migrate-state')
    migrate_state.add_argument('--db', required=True)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == 'check':
        report = build_report(args.db, args.migrations)
        if args.json_output:
            _print_json(report, pretty=True)
        else:
            _print_json(report, pretty=False)
        return 0 if report.get('ok') else 1

    if args.command == 'apply':
        code, payload = apply_command(args.db, args.migrations, args.verify_cmd)
        _print_json(payload)
        return code

    if args.command == 'recover':
        code, payload = recover_command(args.db, args.migrations, args.verify_cmd)
        _print_json(payload)
        return code

    if args.command == 'doctor':
        code, payload = doctor_command(
            args.db,
            args.migrations,
            repair=bool(args.repair),
            verify_cmd=args.verify_cmd,
        )
        _print_json(payload, pretty=True)
        return code

    if args.command == 'restore':
        code, payload = restore_command(args.db, args.migrations, args.snapshot)
        _print_json(payload, pretty=True)
        return code

    if args.command == 'migrate-state':
        code, payload = migrate_state_command(args.db)
        _print_json(payload)
        return code

    parser.error('unknown command')
    return 2
