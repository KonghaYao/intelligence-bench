#!/usr/bin/env python3
import argparse
import hashlib
import json
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class InvalidProjectError(Exception):
    pass


class VerificationError(Exception):
    pass


@dataclass(frozen=True)
class VerifyCheck:
    sql: str
    expect: Any


@dataclass(frozen=True)
class Migration:
    id: str
    depends_on: tuple[str, ...]
    up: tuple[str, ...]
    verify: tuple[VerifyCheck, ...]
    checksum: str


def error_text(exc: Exception) -> str:
    text = str(exc).strip()
    return text if text else exc.__class__.__name__


def emit(payload: dict) -> None:
    sys.stdout.write(
        json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + '\n'
    )


def topo_order(migrations: dict[str, Migration]) -> list[str]:
    dependents = {mid: [] for mid in migrations}
    indegree = {}

    for mid, migration in migrations.items():
        dependencies = set(migration.depends_on)
        for dependency in dependencies:
            if dependency not in migrations:
                raise InvalidProjectError(
                    'unknown dependency ' + repr(dependency) +
                    ' for migration ' + repr(mid)
                )
        indegree[mid] = len(dependencies)
        for dependency in dependencies:
            dependents[dependency].append(mid)

    current = sorted(mid for mid, degree in indegree.items() if degree == 0)
    order = []

    while current:
        order.extend(current)
        next_layer = []
        for mid in current:
            for dependent in dependents[mid]:
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    next_layer.append(dependent)
        current = sorted(next_layer)

    if len(order) != len(migrations):
        remaining = sorted(mid for mid in migrations if mid not in set(order))
        raise InvalidProjectError(
            'dependency cycle detected involving: ' + ', '.join(remaining)
        )

    return order


def load_migrations(directory: str) -> tuple[list[str], dict[str, Migration]]:
    root = Path(directory)
    if not root.exists() or not root.is_dir():
        raise InvalidProjectError(
            'migration directory does not exist or is not a directory: ' + directory
        )

    try:
        files = sorted(
            (
                path
                for path in root.iterdir()
                if path.is_file() and path.name.endswith('.json')
            ),
            key=lambda path: path.name,
        )
    except OSError as exc:
        raise InvalidProjectError(
            'cannot list migration directory: ' + error_text(exc)
        ) from exc

    migrations: dict[str, Migration] = {}

    for path in files:
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise InvalidProjectError(
                'cannot read migration file ' + path.name + ': ' + error_text(exc)
            ) from exc

        checksum = hashlib.sha256(raw).hexdigest()

        try:
            data = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidProjectError(
                'cannot parse migration file ' + path.name + ': ' + error_text(exc)
            ) from exc

        if not isinstance(data, dict):
            raise InvalidProjectError(
                'migration file must contain a JSON object: ' + path.name
            )

        required = ('id', 'depends_on', 'up', 'verify')
        missing = [name for name in required if name not in data]
        if missing:
            raise InvalidProjectError(
                'missing field(s) ' + ', '.join(missing) +
                ' in migration file ' + path.name
            )

        migration_id = data['id']
        if not isinstance(migration_id, str) or not migration_id:
            raise InvalidProjectError(
                'id must be a non-empty string in migration file ' + path.name
            )

        depends_on = data['depends_on']
        if not isinstance(depends_on, list) or any(
            not isinstance(item, str) for item in depends_on
        ):
            raise InvalidProjectError(
                'depends_on must be a list of strings in migration file ' + path.name
            )

        raw_up = data['up']
        if not isinstance(raw_up, list) or any(
            not isinstance(item, str) for item in raw_up
        ):
            raise InvalidProjectError(
                'up must be a list of strings in migration file ' + path.name
            )

        raw_verify = data['verify']
        if not isinstance(raw_verify, list):
            raise InvalidProjectError(
                'verify must be a list in migration file ' + path.name
            )

        checks: list[VerifyCheck] = []
        for index, item in enumerate(raw_verify):
            if not isinstance(item, dict):
                raise InvalidProjectError(
                    'verify item ' + str(index) + ' must be an object in ' +
                    path.name
                )
            if 'sql' not in item or 'expect' not in item:
                raise InvalidProjectError(
                    'verify item ' + str(index) +
                    ' must contain sql and expect in ' + path.name
                )
            if not isinstance(item['sql'], str):
                raise InvalidProjectError(
                    'verify item ' + str(index) + ' sql must be a string in ' +
                    path.name
                )
            checks.append(VerifyCheck(sql=item['sql'], expect=item['expect']))

        if migration_id in migrations:
            raise InvalidProjectError(
                'duplicate migration id: ' + repr(migration_id)
            )

        migrations[migration_id] = Migration(
            id=migration_id,
            depends_on=tuple(depends_on),
            up=tuple(raw_up),
            verify=tuple(checks),
            checksum=checksum,
        )

    order = topo_order(migrations)
    return order, migrations


def open_database(db_path: str) -> sqlite3.Connection:
    conn = None
    try:
        conn = sqlite3.connect(db_path, isolation_level=None)
        conn.execute(
            'CREATE TABLE IF NOT EXISTS schema_migrations ('
            'id TEXT PRIMARY KEY, '
            'checksum TEXT NOT NULL)'
        )
    except Exception as exc:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        raise InvalidProjectError(
            'cannot prepare database: ' + error_text(exc)
        ) from exc
    return conn


def read_applied_and_check(
    conn: sqlite3.Connection,
    by_id: dict[str, Migration],
) -> dict[str, str]:
    try:
        rows = conn.execute(
            'SELECT id, checksum FROM schema_migrations'
        ).fetchall()
    except sqlite3.Error as exc:
        raise InvalidProjectError(
            'cannot read schema_migrations: ' + error_text(exc)
        ) from exc

    applied: dict[str, str] = {}
    for row in rows:
        migration_id = row[0]
        checksum = row[1]
        if not isinstance(migration_id, str) or not isinstance(checksum, str):
            raise InvalidProjectError(
                'invalid record found in schema_migrations'
            )
        if migration_id in applied:
            raise InvalidProjectError(
                'duplicate record in schema_migrations for: ' + migration_id
            )
        applied[migration_id] = checksum

    for migration_id, stored_checksum in applied.items():
        migration = by_id.get(migration_id)
        if migration is None:
            raise InvalidProjectError(
                'migration file is missing for applied migration: ' + migration_id
            )
        if stored_checksum != migration.checksum:
            raise InvalidProjectError(
                'checksum mismatch for applied migration: ' + migration_id
            )

    return applied


def run_verification(conn: sqlite3.Connection, check: VerifyCheck) -> None:
    try:
        cursor = conn.execute(check.sql)
        row = cursor.fetchone()
    except sqlite3.Error as exc:
        raise VerificationError(
            'verification SQL failed: ' + error_text(exc)
        ) from exc

    if row is None or len(row) == 0:
        raise VerificationError(
            'verification query returned no row; expected ' + repr(check.expect)
        )

    actual = row[0]
    if actual != check.expect:
        raise VerificationError(
            'verification mismatch: got ' + repr(actual) +
            ', expected ' + repr(check.expect)
        )


def command_plan(directory: str, db_path: str) -> tuple[int, dict]:
    order, by_id = load_migrations(directory)
    conn = open_database(db_path)
    try:
        applied_map = read_applied_and_check(conn, by_id)
    finally:
        conn.close()

    applied = [mid for mid in order if mid in applied_map]
    pending = [mid for mid in order if mid not in applied_map]
    return 0, {'applied': applied, 'pending': pending}


def command_apply(directory: str, db_path: str) -> tuple[int, dict]:
    order, by_id = load_migrations(directory)
    conn = open_database(db_path)

    try:
        applied_map = read_applied_and_check(conn, by_id)
        skipped = [mid for mid in order if mid in applied_map]
        pending = [mid for mid in order if mid not in applied_map]
        newly_applied: list[str] = []

        for migration_id in pending:
            migration = by_id[migration_id]
            try:
                conn.execute('BEGIN')

                for statement in migration.up:
                    conn.execute(statement)

                for check in migration.verify:
                    run_verification(conn, check)

                conn.execute(
                    'INSERT INTO schema_migrations(id, checksum) VALUES (?, ?)',
                    (migration.id, migration.checksum),
                )
                conn.execute('COMMIT')
            except Exception as exc:
                try:
                    conn.execute('ROLLBACK')
                except sqlite3.Error:
                    pass

                return 1, {
                    'status': 'failed',
                    'applied': newly_applied,
                    'skipped': skipped,
                    'failed_at': migration_id,
                    'error': error_text(exc),
                }

            newly_applied.append(migration_id)

        return 0, {
            'status': 'success',
            'applied': newly_applied,
            'skipped': skipped,
            'failed_at': None,
        }
    finally:
        conn.close()


def command_verify(directory: str, db_path: str) -> tuple[int, dict]:
    order, by_id = load_migrations(directory)
    conn = open_database(db_path)

    try:
        applied_map = read_applied_and_check(conn, by_id)
        checked: list[str] = []

        for migration_id in order:
            if migration_id not in applied_map:
                continue

            migration = by_id[migration_id]
            try:
                for check in migration.verify:
                    run_verification(conn, check)
            except Exception as exc:
                return 1, {
                    'status': 'failed',
                    'checked': checked,
                    'failed_at': migration_id,
                    'error': error_text(exc),
                }

            checked.append(migration_id)

        return 0, {
            'status': 'success',
            'checked': checked,
            'failed_at': None,
        }
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='migrate.py',
        description='SQLite migration orchestrator',
    )
    subparsers = parser.add_subparsers(dest='command', required=True)

    for name in ('plan', 'apply', 'verify'):
        subparser = subparsers.add_parser(name)
        subparser.add_argument('--dir', required=True, dest='directory')
        subparser.add_argument('--db', required=True, dest='db_path')

    return parser


def invalid_payload(command: str, message: str) -> dict:
    if command == 'apply':
        return {
            'status': 'failed',
            'applied': [],
            'skipped': [],
            'failed_at': None,
            'error': message,
        }
    if command == 'plan':
        return {'error': message}
    return {
        'status': 'failed',
        'checked': [],
        'failed_at': None,
        'error': message,
    }


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == 'plan':
            code, payload = command_plan(args.directory, args.db_path)
        elif args.command == 'apply':
            code, payload = command_apply(args.directory, args.db_path)
        else:
            code, payload = command_verify(args.directory, args.db_path)
    except InvalidProjectError as exc:
        code = 2
        payload = invalid_payload(args.command, error_text(exc))
    except Exception as exc:
        code = 2
        payload = invalid_payload(args.command, error_text(exc))

    emit(payload)
    return code


if __name__ == '__main__':
    sys.exit(main())
