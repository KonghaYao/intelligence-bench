import argparse
import hashlib
import heapq
import json
import math
import os
import sqlite3
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path


class InvalidInput(Exception):
    pass


@dataclass
class ScriptSpec:
    id: str
    team: str
    depends_on: list
    file: str
    sha256: str
    sql_text: str | None = None


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise InvalidInput(message)


def _issue(code, subject, detail):
    return {'code': str(code), 'subject': str(subject), 'detail': str(detail)}


def _finalize_issues(issues):
    unique = {}
    for item in issues:
        key = (item['code'], item['subject'], item['detail'])
        unique[key] = item
    return [unique[key] for key in sorted(unique)]


def _read_json(path, label):
    try:
        text = path.read_text(encoding='utf-8-sig')
    except (OSError, UnicodeError) as exc:
        raise InvalidInput(f'cannot read {label}: {exc}') from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise InvalidInput(f'invalid JSON in {label}: {exc.msg}') from exc


def _parse_manifest(raw):
    if not isinstance(raw, dict) or 'scripts' not in raw or not isinstance(raw['scripts'], list):
        raise InvalidInput('manifest must be an object with a scripts array')

    specs = []
    for index, item in enumerate(raw['scripts']):
        if not isinstance(item, dict):
            raise InvalidInput(f'manifest script at index {index} must be an object')
        for key in ('id', 'team', 'depends_on', 'file', 'sha256'):
            if key not in item:
                raise InvalidInput(f'manifest script at index {index} is missing {key}')
        script_id = item['id']
        team = item['team']
        depends_on = item['depends_on']
        file_name = item['file']
        sha256 = item['sha256']
        if not isinstance(script_id, str) or not script_id:
            raise InvalidInput(f'manifest script at index {index} has invalid id')
        if not isinstance(team, str):
            raise InvalidInput(f'manifest script {script_id!r} has invalid team')
        if not isinstance(depends_on, list) or not all(isinstance(v, str) for v in depends_on):
            raise InvalidInput(f'manifest script {script_id!r} has invalid depends_on')
        if not isinstance(file_name, str) or not file_name:
            raise InvalidInput(f'manifest script {script_id!r} has invalid file')
        if not isinstance(sha256, str):
            raise InvalidInput(f'manifest script {script_id!r} has invalid sha256')
        specs.append(ScriptSpec(script_id, team, list(depends_on), file_name, sha256))
    return specs


def _normalize_flag(value, label):
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    raise InvalidInput(f'{label} must be 0, 1, or boolean')


def _parse_expected(raw):
    if not isinstance(raw, dict) or 'tables' not in raw or not isinstance(raw['tables'], dict):
        raise InvalidInput('expected schema must be an object with a tables object')

    allowed_types = {'TEXT', 'INTEGER', 'REAL', 'BLOB', 'NUMERIC'}
    tables = {}
    for table_name, table_info in raw['tables'].items():
        if not isinstance(table_name, str) or not isinstance(table_info, dict):
            raise InvalidInput('expected schema table entry is invalid')
        if 'columns' not in table_info or 'indexes' not in table_info:
            raise InvalidInput(f'expected schema table {table_name!r} is incomplete')
        columns_raw = table_info['columns']
        indexes_raw = table_info['indexes']
        if not isinstance(columns_raw, dict):
            raise InvalidInput(f'expected schema table {table_name!r} columns must be an object')
        if not isinstance(indexes_raw, list) or not all(isinstance(v, str) for v in indexes_raw):
            raise InvalidInput(f'expected schema table {table_name!r} indexes must be an array of strings')

        columns = {}
        for column_name, column_info in columns_raw.items():
            if not isinstance(column_name, str) or not isinstance(column_info, dict):
                raise InvalidInput(f'expected schema column in {table_name!r} is invalid')
            for key in ('type', 'notnull', 'pk'):
                if key not in column_info:
                    raise InvalidInput(f'expected schema column {table_name}.{column_name} is missing {key}')
            col_type = column_info['type']
            if not isinstance(col_type, str):
                raise InvalidInput(f'expected schema column {table_name}.{column_name} has invalid type')
            col_type = col_type.strip().upper()
            if col_type not in allowed_types:
                raise InvalidInput(f'expected schema column {table_name}.{column_name} has unsupported type')
            notnull = _normalize_flag(column_info['notnull'], f'expected schema column {table_name}.{column_name} notnull')
            pk_raw = column_info['pk']
            if isinstance(pk_raw, bool):
                pk = 1 if pk_raw else 0
            elif isinstance(pk_raw, int) and pk_raw >= 0:
                pk = pk_raw
            else:
                raise InvalidInput(f'expected schema column {table_name}.{column_name} has invalid pk')
            columns[column_name] = {'type': col_type, 'notnull': notnull, 'pk': pk}
        tables[table_name] = {'columns': columns, 'indexes': set(indexes_raw)}
    return {'tables': tables}


def _parse_invariants(raw):
    if not isinstance(raw, list):
        raise InvalidInput('invariants must be an array')
    items = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise InvalidInput(f'invariant at index {index} must be an object')
        for key in ('name', 'sql', 'expect'):
            if key not in item:
                raise InvalidInput(f'invariant at index {index} is missing {key}')
        if not isinstance(item['name'], str) or not isinstance(item['sql'], str):
            raise InvalidInput(f'invariant at index {index} has invalid name or sql')
        items.append({'name': item['name'], 'sql': item['sql'], 'expect': item['expect']})
    return items


def _load_script_texts(specs, base_dir, issues):
    for spec in specs:
        path = Path(spec.file)
        if not path.is_absolute():
            path = base_dir / path
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            issues.append(_issue('MISSING_SCRIPT', spec.id, f'missing file: {spec.file}'))
            continue
        except OSError as exc:
            raise InvalidInput(f'cannot read SQL file {spec.file!r}: {exc}') from exc

        actual = hashlib.sha256(data).hexdigest()
        expected = spec.sha256.strip().lower()
        if actual != expected:
            issues.append(_issue('CHECKSUM_MISMATCH', spec.id, f'expected {expected}, actual {actual}'))

        try:
            spec.sql_text = data.decode('utf-8-sig')
        except UnicodeDecodeError as exc:
            raise InvalidInput(f'SQL file {spec.file!r} is not readable as UTF-8: {exc}') from exc


def _build_order(specs, id_set, issues):
    first_by_id = {}
    for spec in specs:
        if spec.id not in first_by_id:
            first_by_id[spec.id] = spec

    deps_by_id = {}
    dependents = {script_id: [] for script_id in first_by_id}
    indegree = {}

    for script_id in sorted(first_by_id):
        deps = {dep for dep in first_by_id[script_id].depends_on if dep in id_set}
        deps_by_id[script_id] = deps
        indegree[script_id] = len(deps)

    for script_id, deps in deps_by_id.items():
        for dep in deps:
            dependents[dep].append(script_id)

    heap = [script_id for script_id, degree in indegree.items() if degree == 0]
    heapq.heapify(heap)
    order = []
    processed = set()

    while heap:
        current = heapq.heappop(heap)
        if current in processed:
            continue
        processed.add(current)
        order.append(current)
        for dependent in dependents[current]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(heap, dependent)

    remaining = sorted(script_id for script_id in first_by_id if script_id not in processed)
    if remaining:
        issues.append(_issue(
            'DEPENDENCY_CYCLE',
            remaining[0],
            'dependency cycle involving: ' + ', '.join(remaining),
        ))
    return order


def _split_sql(sql):
    statements = []
    buf = []
    i = 0
    n = len(sql)
    state = None
    single_quote = chr(39)
    double_quote = chr(34)
    backtick = chr(96)

    while i < n:
        c = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ''

        if state is None:
            if c in (single_quote, double_quote, backtick):
                state = c
                buf.append(c)
                i += 1
                continue
            if c == '[':
                state = ']'
                buf.append(c)
                i += 1
                continue
            if c == '-' and nxt == '-':
                state = '--'
                buf.append(c)
                buf.append(nxt)
                i += 2
                continue
            if c == '/' and nxt == '*':
                state = '/*'
                buf.append(c)
                buf.append(nxt)
                i += 2
                continue
            if c == ';':
                text = ''.join(buf)
                if _has_sql_token(text):
                    statements.append(text.strip())
                buf = []
                i += 1
                continue
            buf.append(c)
            i += 1
            continue

        if state == '--':
            buf.append(c)
            i += 1
            if c == '\n':
                state = None
            continue

        if state == '/*':
            buf.append(c)
            if c == '*' and i + 1 < n and sql[i + 1] == '/':
                buf.append('/')
                i += 2
                state = None
            else:
                i += 1
            continue

        if state == ']':
            buf.append(c)
            i += 1
            if c == ']':
                state = None
            continue

        buf.append(c)
        if c == state:
            if i + 1 < n and sql[i + 1] == state:
                buf.append(state)
                i += 2
                continue
            state = None
        i += 1

    tail = ''.join(buf)
    if _has_sql_token(tail):
        statements.append(tail.strip())
    return statements


def _has_sql_token(text):
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
            continue
        if c == '-' and i + 1 < n and text[i + 1] == '-':
            i += 2
            while i < n and text[i] != '\n':
                i += 1
            continue
        if c == '/' and i + 1 < n and text[i + 1] == '*':
            end = text.find('*/', i + 2)
            if end < 0:
                return False
            i = end + 2
            continue
        return True
    return False


def _quote_ident(name):
    dq = chr(34)
    return dq + name.replace(dq, dq + dq) + dq


def _check_schema(conn, expected):
    issues = []
    expected_tables = expected['tables']

    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    actual_tables = {
        row[0] for row in rows
        if isinstance(row[0], str) and not row[0].lower().startswith('sqlite_')
    }
    expected_names = set(expected_tables)

    for table_name in sorted(expected_names - actual_tables):
        issues.append(_issue('SCHEMA_MISMATCH', f'table:{table_name}', 'missing table'))
    for table_name in sorted(actual_tables - expected_names):
        issues.append(_issue('SCHEMA_MISMATCH', f'table:{table_name}', 'unexpected table'))

    for table_name in sorted(expected_names & actual_tables):
        expected_table = expected_tables[table_name]
        expected_columns = expected_table['columns']

        quoted = _quote_ident(table_name)
        column_rows = conn.execute(f'PRAGMA table_info({quoted})').fetchall()
        actual_columns = {}
        for row in column_rows:
            actual_columns[row[1]] = {
                'type': (row[2] or '').strip().upper(),
                'notnull': int(row[3]),
                'pk': int(row[5]),
            }

        expected_column_names = set(expected_columns)
        actual_column_names = set(actual_columns)

        for column_name in sorted(expected_column_names - actual_column_names):
            issues.append(_issue('SCHEMA_MISMATCH', f'column:{table_name}.{column_name}', 'missing column'))
        for column_name in sorted(actual_column_names - expected_column_names):
            issues.append(_issue('SCHEMA_MISMATCH', f'column:{table_name}.{column_name}', 'unexpected column'))

        for column_name in sorted(expected_column_names & actual_column_names):
            exp = expected_columns[column_name]
            act = actual_columns[column_name]
            differences = []
            if exp['type'] != act['type']:
                differences.append(f'type expected={exp["type"]} actual={act["type"]}')
            if exp['notnull'] != act['notnull']:
                differences.append(f'notnull expected={exp["notnull"]} actual={act["notnull"]}')
            if exp['pk'] != act['pk']:
                differences.append(f'pk expected={exp["pk"]} actual={act["pk"]}')
            if differences:
                issues.append(_issue('SCHEMA_MISMATCH', f'column:{table_name}.{column_name}', '; '.join(differences)))

        index_rows = conn.execute(f'PRAGMA index_list({quoted})').fetchall()
        actual_indexes = {
            row[1] for row in index_rows
            if isinstance(row[1], str) and not row[1].lower().startswith('sqlite_')
        }
        expected_indexes = expected_table['indexes']

        for index_name in sorted(expected_indexes - actual_indexes):
            issues.append(_issue('SCHEMA_MISMATCH', f'index:{table_name}.{index_name}', 'missing index'))
        for index_name in sorted(actual_indexes - expected_indexes):
            issues.append(_issue('SCHEMA_MISMATCH', f'index:{table_name}.{index_name}', 'unexpected index'))

    return issues


def _json_safe_value(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, list):
        return [_json_safe_value(v) for v in value]
    if isinstance(value, tuple):
        return [_json_safe_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe_value(v) for k, v in value.items()}
    return str(value)


def _display_value(value):
    try:
        return json.dumps(_json_safe_value(value), ensure_ascii=False, sort_keys=True)
    except Exception:
        return repr(value)


def _values_equal(actual, expected):
    if isinstance(actual, bool) or isinstance(expected, bool):
        return actual == expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        if isinstance(actual, int) and isinstance(expected, int):
            return actual == expected
        try:
            actual_float = float(actual)
            expected_float = float(expected)
        except (OverflowError, ValueError):
            return actual == expected
        if not (math.isfinite(actual_float) and math.isfinite(expected_float)):
            return actual_float == expected_float
        return abs(actual_float - expected_float) <= 1e-6
    return actual == expected


def _run_invariants(conn, invariants):
    results = []
    issues = []

    for invariant in invariants:
        name = invariant['name']
        expected = invariant['expect']
        actual = None
        passed = False

        try:
            cursor = conn.execute(invariant['sql'])
            rows = cursor.fetchall()
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            results.append({
                'name': name,
                'passed': False,
                'actual': None,
                'expected': _json_safe_value(expected),
            })
            issues.append(_issue('INVARIANT_FAILED', name, f'query error: {message}'))
            continue

        if len(rows) != 1 or len(rows[0]) != 1:
            row_count = len(rows)
            column_count = len(rows[0]) if rows else 0
            results.append({
                'name': name,
                'passed': False,
                'actual': None,
                'expected': _json_safe_value(expected),
            })
            issues.append(_issue(
                'INVARIANT_FAILED',
                name,
                f'expected one row and one column, got {row_count} rows and {column_count} columns',
            ))
            continue

        actual = rows[0][0]
        passed = _values_equal(actual, expected)
        results.append({
            'name': name,
            'passed': bool(passed),
            'actual': _json_safe_value(actual),
            'expected': _json_safe_value(expected),
        })
        if not passed:
            issues.append(_issue(
                'INVARIANT_FAILED',
                name,
                f'actual={_display_value(actual)} expected={_display_value(expected)}',
            ))

    return results, issues


def _build_scripts_report(specs, statuses, errors, default_status='skipped'):
    result = []
    for spec in specs:
        status = statuses.get(spec.id, default_status)
        error = errors.get(spec.id) if status == 'failed' else None
        result.append({'id': spec.id, 'status': status, 'error': error})
    return result


def _assemble_report(order, scripts_report, invariants_report, issues):
    finalized = _finalize_issues(issues)
    passed_scripts = sum(1 for item in scripts_report if item['status'] == 'ok')
    return {
        'accepted': len(finalized) == 0,
        'order': list(order),
        'scripts': scripts_report,
        'invariants': invariants_report,
        'issues': finalized,
        'summary': {
            'script_count': len(scripts_report),
            'passed_script_count': passed_scripts,
            'issue_count': len(finalized),
        },
    }


def _cleanup_db_files(path, include_main=True):
    suffixes = ['-journal', '-wal', '-shm']
    if include_main:
        suffixes.insert(0, '')
    for suffix in suffixes:
        candidate = Path(str(path) + suffix)
        try:
            candidate.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        report,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    with open(path, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(payload)
        handle.write('\n')


def run_apply(manifest_arg, expected_arg, invariants_arg, db_arg, report_arg):
    manifest_path = Path(manifest_arg)
    expected_path = Path(expected_arg)
    invariants_path = Path(invariants_arg)
    db_path = Path(db_arg)
    report_path = Path(report_arg)

    raw_manifest = _read_json(manifest_path, 'manifest')
    specs = _parse_manifest(raw_manifest)
    raw_expected = _read_json(expected_path, 'expected schema')
    expected = _parse_expected(raw_expected)
    raw_invariants = _read_json(invariants_path, 'invariants')
    invariants = _parse_invariants(raw_invariants)

    issues = []

    id_counts = Counter(spec.id for spec in specs)
    for script_id in sorted(script_id for script_id, count in id_counts.items() if count > 1):
        issues.append(_issue(
            'DUPLICATE_ID',
            script_id,
            f'id appears {id_counts[script_id]} times',
        ))

    _load_script_texts(specs, manifest_path.parent, issues)

    id_set = set(id_counts)
    for spec in specs:
        for dependency in sorted(set(spec.depends_on)):
            if dependency not in id_set:
                issues.append(_issue(
                    'UNKNOWN_DEPENDENCY',
                    spec.id,
                    f'unknown dependency: {dependency}',
                ))

    order = _build_order(specs, id_set, issues)

    if issues:
        _cleanup_db_files(db_path)
        scripts_report = _build_scripts_report(specs, {}, {}, 'skipped')
        report = _assemble_report(order, scripts_report, [], issues)
        _write_report(report_path, report)
        return 1

    db_path.parent.mkdir(parents=True, exist_ok=True)
    _cleanup_db_files(db_path)

    fd, temp_name = tempfile.mkstemp(
        prefix='.' + db_path.name + '.',
        suffix='.tmp',
        dir=str(db_path.parent),
    )
    os.close(fd)
    temp_path = Path(temp_name)

    by_id = {spec.id: spec for spec in specs}
    statuses = {script_id: 'skipped' for script_id in order}
    errors = {}
    run_issues = []
    invariant_report = []
    committed = False

    conn = sqlite3.connect(str(temp_path), isolation_level=None)
    try:
        begin_failed = False
        try:
            conn.execute('BEGIN IMMEDIATE')
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            subject = order[0] if order else 'database'
            if order:
                statuses[subject] = 'failed'
                errors[subject] = message
            run_issues.append(_issue('SQL_ERROR', subject, message))
            begin_failed = True

        if not begin_failed:
            script_failed = False
            for script_id in order:
                spec = by_id[script_id]
                try:
                    for statement in _split_sql(spec.sql_text or ''):
                        conn.execute(statement)
                except Exception as exc:
                    message = str(exc) or exc.__class__.__name__
                    statuses[script_id] = 'failed'
                    errors[script_id] = message
                    run_issues.append(_issue('SQL_ERROR', script_id, message))
                    script_failed = True
                    break
                else:
                    statuses[script_id] = 'ok'

            if script_failed:
                try:
                    conn.rollback()
                except Exception:
                    pass
            else:
                try:
                    run_issues.extend(_check_schema(conn, expected))
                    invariant_report, invariant_issues = _run_invariants(conn, invariants)
                    run_issues.extend(invariant_issues)
                except Exception as exc:
                    message = str(exc) or exc.__class__.__name__
                    subject = order[-1] if order else 'database'
                    if order:
                        statuses[subject] = 'failed'
                        errors[subject] = message
                    run_issues.append(_issue('SQL_ERROR', subject, message))

                if run_issues:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                else:
                    try:
                        conn.execute('COMMIT')
                        committed = True
                    except Exception as exc:
                        message = 'COMMIT failed: ' + (str(exc) or exc.__class__.__name__)
                        subject = order[-1] if order else 'database'
                        if order:
                            statuses[subject] = 'failed'
                            errors[subject] = message
                        run_issues.append(_issue('SQL_ERROR', subject, message))
                        try:
                            conn.rollback()
                        except Exception:
                            pass
    finally:
        conn.close()

    scripts_report = _build_scripts_report(specs, statuses, errors, 'skipped')

    if committed and not run_issues:
        _cleanup_db_files(db_path, include_main=False)
        os.replace(str(temp_path), str(db_path))
        report = _assemble_report(order, scripts_report, invariant_report, run_issues)
        _write_report(report_path, report)
        return 0

    _cleanup_db_files(temp_path)
    _cleanup_db_files(db_path)
    report = _assemble_report(order, scripts_report, invariant_report, run_issues)
    _write_report(report_path, report)
    return 1


def main(argv=None):
    parser = _ArgumentParser(prog='migration_accept')
    parser.add_argument('command', choices=['apply'])
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--expected', required=True)
    parser.add_argument('--invariants', required=True)
    parser.add_argument('--db', required=True)
    parser.add_argument('--report', required=True)

    try:
        args = parser.parse_args(argv)
        return run_apply(
            args.manifest,
            args.expected,
            args.invariants,
            args.db,
            args.report,
        )
    except InvalidInput as exc:
        sys.stderr.write(f'INVALID_INPUT: {exc}\n')
        return 2
