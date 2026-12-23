from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import shutil
import sqlite3
from collections import Counter
from pathlib import Path


class InvalidInput(Exception):
    pass


_ALLOWED_TYPES = {'TEXT', 'INTEGER', 'REAL'}
_INTEGER_RE = re.compile(r'[+-]?[0-9]+')


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_number(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _read_json(path: Path):
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise InvalidInput(f'cannot read {path.name}: {exc}') from exc

    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise InvalidInput(f'{path.name} is not valid UTF-8: {exc}') from exc

    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InvalidInput(f'cannot parse {path.name}: {exc}') from exc

    return value, raw


def _load_inputs(input_dir: Path):
    contract, contract_raw = _read_json(input_dir / 'contract.json')
    metrics, metrics_raw = _read_json(input_dir / 'metrics.json')

    if not isinstance(contract, dict):
        raise InvalidInput('contract.json root must be an object')
    raw_tables = contract.get('tables')
    if not isinstance(raw_tables, dict):
        raise InvalidInput('contract.json is missing tables object')

    normalized_tables = {}

    for table_name, table_cfg in raw_tables.items():
        if not isinstance(table_name, str) or not table_name:
            raise InvalidInput('table name must be a non-empty string')
        if not isinstance(table_cfg, dict):
            raise InvalidInput(f'table {table_name} must be an object')

        raw_columns = table_cfg.get('columns')
        if not isinstance(raw_columns, list) or not raw_columns:
            raise InvalidInput(f'table {table_name} is missing columns')

        columns = []
        seen_names = set()
        for raw_col in raw_columns:
            if not isinstance(raw_col, dict):
                raise InvalidInput(f'table {table_name} has invalid column')

            name = raw_col.get('name')
            col_type = raw_col.get('type')
            nullable = raw_col.get('nullable')
            pk = raw_col.get('pk')

            if not isinstance(name, str) or not name:
                raise InvalidInput(f'table {table_name} has invalid column name')
            if name in seen_names:
                raise InvalidInput(f'table {table_name} has duplicate column {name}')
            if col_type not in _ALLOWED_TYPES:
                raise InvalidInput(f'table {table_name} column {name} has invalid type')
            if not isinstance(nullable, bool):
                raise InvalidInput(f'table {table_name} column {name} nullable must be boolean')
            if not isinstance(pk, bool):
                raise InvalidInput(f'table {table_name} column {name} pk must be boolean')

            seen_names.add(name)
            columns.append({
                'name': name,
                'type': col_type,
                'nullable': nullable,
                'pk': pk,
            })

        row_min = table_cfg.get('row_min')
        if row_min is not None:
            if isinstance(row_min, bool) or not isinstance(row_min, int) or row_min < 0:
                raise InvalidInput(f'table {table_name} row_min must be a non-negative integer')

        raw_fks = table_cfg.get('foreign_keys', [])
        if not isinstance(raw_fks, list):
            raise InvalidInput(f'table {table_name} foreign_keys must be an array')

        foreign_keys = []
        for raw_fk in raw_fks:
            if not isinstance(raw_fk, dict):
                raise InvalidInput(f'table {table_name} has invalid foreign key')
            column = raw_fk.get('column')
            ref_table = raw_fk.get('ref_table')
            ref_column = raw_fk.get('ref_column')
            if not all(isinstance(x, str) and x for x in (column, ref_table, ref_column)):
                raise InvalidInput(f'table {table_name} has invalid foreign key fields')
            if column not in seen_names:
                raise InvalidInput(f'table {table_name} foreign key column {column} does not exist')
            foreign_keys.append({
                'column': column,
                'ref_table': ref_table,
                'ref_column': ref_column,
            })

        normalized_tables[table_name] = {
            'columns': columns,
            'foreign_keys': foreign_keys,
            'row_min': row_min,
        }

    column_sets = {
        table_name: {col['name'] for col in table_cfg['columns']}
        for table_name, table_cfg in normalized_tables.items()
    }

    for table_name, table_cfg in normalized_tables.items():
        for fk in table_cfg['foreign_keys']:
            ref_table = fk['ref_table']
            ref_column = fk['ref_column']
            if ref_table not in normalized_tables:
                raise InvalidInput(
                    f'table {table_name} foreign key references missing table {ref_table}'
                )
            if ref_column not in column_sets[ref_table]:
                raise InvalidInput(
                    f'table {table_name} foreign key references missing column '
                    f'{ref_table}.{ref_column}'
                )

    if not isinstance(metrics, dict):
        raise InvalidInput('metrics.json root must be an object')
    definitions = metrics.get('definitions')
    expected = metrics.get('expected')
    if not isinstance(definitions, dict):
        raise InvalidInput('metrics.json is missing definitions object')
    if not isinstance(expected, dict):
        raise InvalidInput('metrics.json is missing expected object')

    if set(definitions.keys()) != set(expected.keys()):
        raise InvalidInput('metrics definitions and expected keys must match')

    for name, sql in definitions.items():
        if not isinstance(name, str) or not name:
            raise InvalidInput('metric name must be a non-empty string')
        if not isinstance(sql, str) or not sql.strip():
            raise InvalidInput(f'metric {name} SQL must be a non-empty string')

    for name, value in expected.items():
        if not _is_number(value):
            raise InvalidInput(f'metric {name} expected value must be a finite number')

    normalized_contract = {'tables': normalized_tables}
    normalized_metrics = {
        'definitions': definitions,
        'expected': expected,
    }
    source_hashes = {
        'contract.json': _sha256_bytes(contract_raw),
        'metrics.json': _sha256_bytes(metrics_raw),
    }

    return normalized_contract, normalized_metrics, source_hashes


def _parse_typed_value(raw: str, col_type: str):
    if col_type == 'TEXT':
        return raw

    stripped = raw.strip()
    if col_type == 'INTEGER':
        if not _INTEGER_RE.fullmatch(stripped):
            raise ValueError('not an integer')
        return int(stripped)

    if col_type == 'REAL':
        value = float(stripped)
        if not math.isfinite(value):
            raise ValueError('not a finite real')
        return value

    raise ValueError('unsupported type')


def _add_issue(issues, code: str, table: str, detail: str):
    issues.append({
        'code': code,
        'table': table,
        'detail': detail,
    })


def _read_tables(input_dir: Path, contract, issues):
    state = {}

    for table_name in sorted(contract['tables'].keys()):
        table_cfg = contract['tables'][table_name]
        columns = table_cfg['columns']
        column_names = [col['name'] for col in columns]
        table_state = {
            'loaded': False,
            'rows': [],
            'row_count': 0,
        }
        state[table_name] = table_state

        path = input_dir / 'tables' / f'{table_name}.csv'
        if not path.is_file():
            _add_issue(issues, 'SCHEMA_MISMATCH', table_name, 'CSV table file is missing')
            continue

        try:
            with path.open('r', encoding='utf-8', newline='') as handle:
                reader = csv.reader(handle)
                try:
                    header = next(reader)
                except StopIteration:
                    header = None

                if header is None:
                    _add_issue(issues, 'SCHEMA_MISMATCH', table_name, 'CSV file has no header')
                    continue

                if len(header) != len(column_names) or set(header) != set(column_names):
                    detail = (
                        f'header columns differ: expected {sorted(column_names)!r}, '
                        f'got {sorted(header)!r}'
                    )
                    _add_issue(issues, 'SCHEMA_MISMATCH', table_name, detail)
                    continue

                table_state['loaded'] = True
                header_positions = {name: idx for idx, name in enumerate(header)}
                row_number = 1

                for row in reader:
                    row_number += 1
                    table_state['row_count'] += 1

                    if len(row) != len(header):
                        detail = (
                            f'row {row_number} has {len(row)} fields, '
                            f'expected {len(header)}'
                        )
                        _add_issue(issues, 'SCHEMA_MISMATCH', table_name, detail)
                        continue

                    values = []
                    for col in columns:
                        raw_value = row[header_positions[col['name']]]
                        col_name = col['name']
                        col_type = col['type']

                        if raw_value == '':
                            values.append(None)
                            if not col['nullable'] or col['pk']:
                                reason = 'primary key' if col['pk'] else 'non-nullable column'
                                detail = (
                                    f'row {row_number} column {col_name} is empty '
                                    f'({reason})'
                                )
                                _add_issue(issues, 'NULL_VIOLATION', table_name, detail)
                            continue

                        try:
                            value = _parse_typed_value(raw_value, col_type)
                        except (ValueError, OverflowError):
                            detail = (
                                f'row {row_number} column {col_name} value '
                                f'{raw_value!r} cannot be parsed as {col_type}'
                            )
                            _add_issue(issues, 'TYPE_MISMATCH', table_name, detail)
                            value = raw_value

                        values.append(value)

                    table_state['rows'].append((row_number, values))

        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            detail = f'cannot read CSV table: {exc}'
            _add_issue(issues, 'SCHEMA_MISMATCH', table_name, detail)

    return state


def _run_table_level_checks(contract, state, issues):
    for table_name in sorted(contract['tables'].keys()):
        table_cfg = contract['tables'][table_name]
        table_state = state[table_name]
        columns = table_cfg['columns']

        pk_positions = [idx for idx, col in enumerate(columns) if col['pk']]
        if pk_positions:
            counts = Counter()
            for _, values in table_state['rows']:
                key = tuple(values[idx] for idx in pk_positions)
                counts[key] += 1

            pk_names = [columns[idx]['name'] for idx in pk_positions]
            for key, count in counts.items():
                if count > 1:
                    key_text = ', '.join(repr(item) for item in key)
                    detail = (
                        f'primary key ({ ", ".join(pk_names) }) value '
                        f'({key_text}) occurs {count} times'
                    )
                    _add_issue(issues, 'PK_VIOLATION', table_name, detail)

        row_min = table_cfg['row_min']
        if row_min is not None and table_state['loaded']:
            if table_state['row_count'] < row_min:
                detail = (
                    f'row count {table_state["row_count"]} is less than '
                    f'minimum {row_min}'
                )
                _add_issue(issues, 'ROW_COUNT_TOO_LOW', table_name, detail)

    for table_name in sorted(contract['tables'].keys()):
        table_cfg = contract['tables'][table_name]
        table_state = state[table_name]
        if not table_state['loaded']:
            continue

        columns = table_cfg['columns']
        column_positions = {col['name']: idx for idx, col in enumerate(columns)}

        for fk in table_cfg['foreign_keys']:
            child_column = fk['column']
            ref_table = fk['ref_table']
            ref_column = fk['ref_column']

            ref_state = state[ref_table]
            if not ref_state['loaded']:
                continue

            ref_cfg = contract['tables'][ref_table]
            ref_positions = {
                col['name']: idx for idx, col in enumerate(ref_cfg['columns'])
            }
            ref_idx = ref_positions[ref_column]
            ref_values = {
                values[ref_idx] for _, values in ref_state['rows']
            }

            child_idx = column_positions[child_column]
            for row_number, values in table_state['rows']:
                value = values[child_idx]
                if value is None:
                    continue
                if value not in ref_values:
                    detail = (
                        f'row {row_number} column {child_column} value {value!r} '
                        f'not found in {ref_table}.{ref_column}'
                    )
                    _add_issue(issues, 'FK_VIOLATION', table_name, detail)


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sqlite_bindable(value):
    if isinstance(value, int) and not isinstance(value, bool):
        if value < -(2 ** 63) or value > 2 ** 63 - 1:
            return str(value)
    return value


def _run_metrics(contract, metrics, state, issues):
    connection = sqlite3.connect(':memory:')
    metric_reports = []
    metric_status = {}

    try:
        for table_name in sorted(contract['tables'].keys()):
            table_cfg = contract['tables'][table_name]
            quoted_table = _quote_identifier(table_name)
            ddl_columns = ', '.join(
                _quote_identifier(col['name']) + ' ' + col['type']
                for col in table_cfg['columns']
            )
            connection.execute(f'CREATE TABLE {quoted_table} ({ddl_columns})')

            table_state = state[table_name]
            if table_state['rows']:
                placeholders = ', '.join('?' for _ in table_cfg['columns'])
                insert_sql = (
                    f'INSERT INTO {quoted_table} VALUES ({placeholders})'
                )
                for _, values in table_state['rows']:
                    bind_values = tuple(_sqlite_bindable(v) for v in values)
                    connection.execute(insert_sql, bind_values)

        connection.commit()

        definitions = metrics['definitions']
        expected_values = metrics['expected']

        for metric_name in sorted(definitions.keys()):
            expected = expected_values[metric_name]
            actual = None
            error_message = None

            try:
                cursor = connection.execute(definitions[metric_name])
                if cursor.description is None or len(cursor.description) != 1:
                    raise ValueError('query must return one column')

                rows = cursor.fetchall()
                if len(rows) != 1:
                    raise ValueError('query must return exactly one row')

                value = rows[0][0]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError('query result is not numeric')
                if not math.isfinite(float(value)):
                    raise ValueError('query result is not finite')

                actual = value

            except Exception as exc:
                error_message = str(exc)
                _add_issue(
                    issues,
                    'METRIC_ERROR',
                    '',
                    f'metric {metric_name}: {error_message}',
                )

            if actual is None:
                metric_reports.append({
                    'name': metric_name,
                    'actual': None,
                    'expected': expected,
                    'passed': False,
                })
                metric_status[metric_name] = {
                    'error': True,
                    'passed': False,
                }
                continue

            passed = abs(float(actual) - float(expected)) <= 1e-6
            if not passed:
                detail = (
                    f'actual={actual!r}, expected={expected!r}, '
                    'absolute error exceeds 1e-6'
                )
                _add_issue(issues, 'METRIC_MISMATCH', '', detail)

            metric_reports.append({
                'name': metric_name,
                'actual': actual,
                'expected': expected,
                'passed': passed,
            })
            metric_status[metric_name] = {
                'error': False,
                'passed': passed,
            }

    finally:
        connection.close()

    metric_reports.sort(key=lambda item: item['name'])
    return metric_reports, metric_status


def _build_quality_report(
    contract,
    state,
    metrics,
    metric_reports,
    metric_status,
    issues,
):
    issue_counts = Counter((issue['code'], issue['table']) for issue in issues)
    checks = []

    for table_name in sorted(contract['tables'].keys()):
        table_cfg = contract['tables'][table_name]
        columns = table_cfg['columns']

        categories = [
            'SCHEMA_MISMATCH',
            'TYPE_MISMATCH',
            'NULL_VIOLATION',
        ]

        if any(col['pk'] for col in columns):
            categories.append('PK_VIOLATION')
        if table_cfg['foreign_keys']:
            categories.append('FK_VIOLATION')
        if table_cfg['row_min'] is not None:
            categories.append('ROW_COUNT_TOO_LOW')

        for code in categories:
            count = issue_counts.get((code, table_name), 0)
            checks.append({
                'code': code,
                'table': table_name,
                'detail': 'ok' if count == 0 else f'{count} issue(s)',
                'passed': count == 0,
            })

    for metric_name in sorted(metrics['definitions'].keys()):
        status = metric_status[metric_name]
        checks.append({
            'code': 'METRIC_ERROR',
            'table': '',
            'detail': metric_name,
            'passed': not status['error'],
        })
        if not status['error']:
            checks.append({
                'code': 'METRIC_MISMATCH',
                'table': '',
                'detail': metric_name,
                'passed': status['passed'],
            })

    issues_sorted = sorted(
        issues,
        key=lambda item: (item['code'], item['table'], item['detail']),
    )
    checks_sorted = sorted(
        checks,
        key=lambda item: (item['code'], item['table'], item['detail']),
    )

    total_rows = sum(table_state['row_count'] for table_state in state.values())

    return {
        'accepted': len(issues_sorted) == 0,
        'checks': checks_sorted,
        'metrics': metric_reports,
        'issues': issues_sorted,
        'summary': {
            'table_count': len(contract['tables']),
            'total_rows': total_rows,
            'issue_count': len(issues_sorted),
        },
    }


def _json_bytes(value) -> bytes:
    text = json.dumps(
        value,
        ensure_ascii=False,
        indent=2,
        allow_nan=False,
    ) + '\n'
    return text.encode('utf-8')


def _format_csv_value(value) -> str:
    if value is None:
        return ''
    return str(value)


def _make_table_csv(contract, state, table_name: str) -> bytes:
    table_cfg = contract['tables'][table_name]
    columns = table_cfg['columns']
    pk_positions = [idx for idx, col in enumerate(columns) if col['pk']]

    rows = state[table_name]['rows']
    sorted_rows = sorted(
        rows,
        key=lambda record: tuple(record[1][idx] for idx in pk_positions),
    )

    buffer = io.StringIO(newline='')
    writer = csv.writer(
        buffer,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator='\n',
    )
    writer.writerow([col['name'] for col in columns])

    for _, values in sorted_rows:
        writer.writerow([_format_csv_value(value) for value in values])

    return buffer.getvalue().encode('utf-8')


def _reset_output_directory(out_dir: Path):
    if out_dir.exists() or out_dir.is_symlink():
        if out_dir.is_dir() and not out_dir.is_symlink():
            shutil.rmtree(out_dir)
        else:
            out_dir.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)


def _write_product_files(out_dir: Path, files):
    _reset_output_directory(out_dir)
    for relative_path in sorted(files.keys()):
        destination = out_dir / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(files[relative_path])


def _create_accepted_outputs(
    contract,
    metrics,
    state,
    source_hashes,
    quality_report,
    metric_reports,
):
    files = {}
    metric_values = {
        report['name']: report['actual']
        for report in metric_reports
    }

    table_hashes = {}
    for table_name in sorted(contract['tables'].keys()):
        table_bytes = _make_table_csv(contract, state, table_name)
        relative_path = f'tables/{table_name}.csv'
        files[relative_path] = table_bytes
        table_hashes[table_name] = _sha256_bytes(table_bytes)

    metrics_payload = {}
    for metric_name in sorted(metric_values.keys()):
        metrics_payload[metric_name] = metric_values[metric_name]
    files['metrics.json'] = _json_bytes(metrics_payload)

    card_tables = []
    for table_name in sorted(contract['tables'].keys()):
        table_cfg = contract['tables'][table_name]
        card_tables.append({
            'name': table_name,
            'row_count': len(state[table_name]['rows']),
            'columns': [
                {
                    'name': col['name'],
                    'type': col['type'],
                    'nullable': col['nullable'],
                    'pk': col['pk'],
                }
                for col in table_cfg['columns']
            ],
            'sha256': table_hashes[table_name],
        })

    card_metrics = {}
    for metric_name in sorted(metrics['definitions'].keys()):
        card_metrics[metric_name] = {
            'definition': metrics['definitions'][metric_name],
            'actual': metric_values[metric_name],
        }

    data_card = {
        'tables': card_tables,
        'metrics': card_metrics,
        'generated_from': {
            'contract.json': source_hashes['contract.json'],
            'metrics.json': source_hashes['metrics.json'],
        },
    }
    files['data_card.json'] = _json_bytes(data_card)
    files['quality-report.json'] = _json_bytes(quality_report)

    manifest_files = []
    for relative_path in sorted(files.keys()):
        data = files[relative_path]
        manifest_files.append({
            'path': relative_path,
            'sha256': _sha256_bytes(data),
            'size': len(data),
        })

    bundle_source = '\n'.join(
        item['path'] + ':' + item['sha256']
        for item in manifest_files
    ).encode('utf-8')

    manifest = {
        'files': manifest_files,
        'bundle_sha256': _sha256_bytes(bundle_source),
    }

    all_files = dict(files)
    all_files['manifest.json'] = _json_bytes(manifest)
    return all_files


def build(input_path, out_path) -> int:
    input_dir = Path(input_path)
    out_dir = Path(out_path)

    contract, metrics, source_hashes = _load_inputs(input_dir)

    issues = []
    state = _read_tables(input_dir, contract, issues)
    _run_table_level_checks(contract, state, issues)
    metric_reports, metric_status = _run_metrics(contract, metrics, state, issues)

    quality_report = _build_quality_report(
        contract,
        state,
        metrics,
        metric_reports,
        metric_status,
        issues,
    )

    if not quality_report['accepted']:
        _write_product_files(
            out_dir,
            {'quality-report.json': _json_bytes(quality_report)},
        )
        return 1

    outputs = _create_accepted_outputs(
        contract,
        metrics,
        state,
        source_hashes,
        quality_report,
        metric_reports,
    )
    _write_product_files(out_dir, outputs)
    return 0
