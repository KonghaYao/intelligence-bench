import re
from .errors import DomainError

_SQL_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_SUPPORTED = {
    'create_table', 'add_column', 'create_index',
    'add_foreign_key', 'drop_column', 'rename_column'
}


def _bad(message):
    raise DomainError('INVALID_REQUEST', message)


def _sql_name(value, label):
    if not isinstance(value, str) or not _SQL_NAME.match(value):
        _bad('invalid ' + label)
    return value


def _change_id(value):
    if (not isinstance(value, str) or not value.strip() or ':' in value
            or any(ch.isspace() for ch in value)):
        _bad('invalid change id')
    return value


def _name_list(value, label, nonempty=True, unique=True):
    if not isinstance(value, list):
        _bad(label + ' must be an array')
    if nonempty and not value:
        _bad(label + ' must not be empty')
    result = []
    seen = set()
    for item in value:
        name = _sql_name(item, label + ' item')
        if unique and name in seen:
            _bad('duplicate name in ' + label)
        seen.add(name)
        result.append(name)
    return result


def _check_expr(value, label):
    if not isinstance(value, (str, int, float, bool)):
        _bad('invalid ' + label)
    if isinstance(value, str) and not value.strip():
        _bad('invalid ' + label)


def _empty_expr(value):
    return value is None or (isinstance(value, str) and not value.strip())


def validate_request(request):
    if not isinstance(request, dict):
        _bad('request must be an object')

    database = request.get('database')
    if not isinstance(database, str) or not database.strip():
        _bad('database must be a non-empty name')

    tables = request.get('tables')
    if not isinstance(tables, list) or not tables:
        _bad('tables must be a non-empty array')

    seen_tables = set()
    for item in tables:
        if not isinstance(item, dict):
            _bad('table entry must be an object')
        name = _sql_name(item.get('name'), 'table name')
        if name in seen_tables:
            _bad('duplicate table name')
        seen_tables.add(name)
        _name_list(item.get('columns'), 'table columns', nonempty=False)
        if item.get('size_class') not in ('large', 'small'):
            _bad('size_class must be large or small')

    changes = request.get('changes')
    if not isinstance(changes, list) or not changes:
        _bad('changes must be a non-empty array')

    seen_ids = set()
    for change in changes:
        if not isinstance(change, dict):
            _bad('change must be an object')
        cid = _change_id(change.get('id'))
        if cid in seen_ids:
            _bad('duplicate change id')
        seen_ids.add(cid)

        ctype = change.get('type')
        if ctype not in _SUPPORTED:
            _bad('unsupported change type')

        if ctype == 'create_table':
            _sql_name(change.get('table'), 'table name')
            _name_list(change.get('columns'), 'create_table columns', nonempty=True)

        elif ctype == 'add_column':
            _sql_name(change.get('table'), 'table name')
            _sql_name(change.get('column'), 'column name')
            nullable = change.get('nullable')
            if not isinstance(nullable, bool):
                _bad('nullable must be boolean')
            backfill = change.get('backfill')
            if backfill is not None:
                _check_expr(backfill, 'backfill')
            if not nullable and _empty_expr(backfill):
                raise DomainError('MISSING_BACKFILL', 'non-nullable column requires backfill')
            default = change.get('default')
            if default is not None:
                _check_expr(default, 'default')

        elif ctype == 'create_index':
            _sql_name(change.get('table'), 'table name')
            _sql_name(change.get('name'), 'index name')
            _name_list(change.get('columns'), 'index columns', nonempty=True)
            if not isinstance(change.get('concurrently'), bool):
                _bad('concurrently must be boolean')

        elif ctype == 'add_foreign_key':
            _sql_name(change.get('table'), 'table name')
            _sql_name(change.get('name'), 'foreign key name')
            local_cols = _name_list(change.get('columns'), 'foreign key columns', nonempty=True)
            _sql_name(change.get('ref_table'), 'referenced table name')
            ref_cols = _name_list(change.get('ref_columns'), 'referenced columns', nonempty=True)
            if len(local_cols) != len(ref_cols):
                _bad('foreign key column count mismatch')

        elif ctype == 'drop_column':
            _sql_name(change.get('table'), 'table name')
            _sql_name(change.get('column'), 'column name')

        elif ctype == 'rename_column':
            _sql_name(change.get('table'), 'table name')
            old_name = _sql_name(change.get('from'), 'source column name')
            new_name = _sql_name(change.get('to'), 'target column name')
            if old_name == new_name:
                _bad('rename source and target must differ')

    return request
