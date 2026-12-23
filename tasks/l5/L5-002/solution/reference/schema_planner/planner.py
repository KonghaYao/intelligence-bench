from .errors import DomainError
from .validation import validate_request
from .schema_state import SchemaState, ColumnState, TableState
from . import templates as T
from .serialize import assemble_output


def plan_request(request):
    validate_request(request)
    state = SchemaState(request['tables'])
    tasks = {}

    def emit_many(items):
        for task in items:
            tid = task['id']
            if tid in tasks:
                raise DomainError('INVALID_REQUEST', 'duplicate task id')
            deps = sorted(set(task['depends_on']))
            for dep in deps:
                if dep == tid or dep not in tasks:
                    raise DomainError('INVALID_REQUEST', 'invalid task dependency')
            task['depends_on'] = deps
            tasks[tid] = task

    def table_dep(table_state):
        if table_state.create_task:
            return {table_state.create_task}
        return set()

    for change in request['changes']:
        cid = change['id']
        ctype = change['type']

        if ctype == 'create_table':
            table = change['table']
            columns = change['columns']
            if state.has_table(table):
                raise DomainError('INVALID_REQUEST', 'table already exists: ' + table)
            built = T.build_create_table(cid, table, columns, set())
            emit_many(built)
            create_tid = built[0]['id']
            cols = {column: ColumnState(availability=create_tid) for column in columns}
            state.tables[table] = TableState(
                name=table,
                size_class='small',
                columns=cols,
                create_task=create_tid
            )

        elif ctype == 'add_column':
            table = change['table']
            column = change['column']
            table_state = state.require_table(table)
            if column in table_state.columns:
                raise DomainError('INVALID_REQUEST', 'column already exists: ' + table + '.' + column)
            base = table_dep(table_state)
            if change['nullable']:
                built = T.build_add_nullable(
                    cid, table, column, change.get('default'), base
                )
                emit_many(built)
                availability = built[0]['id']
            else:
                built = T.build_add_non_nullable(
                    cid, table, column, change.get('backfill'),
                    change.get('default'), base
                )
                emit_many(built)
                availability = built[0]['id']
            table_state.columns[column] = ColumnState(availability=availability)

        elif ctype == 'create_index':
            table = change['table']
            columns = change['columns']
            table_state = state.require_table(table)
            for column in columns:
                state.require_column(table, column)
            if table_state.size_class == 'large' and not change['concurrently']:
                raise DomainError(
                    'BLOCKING_INDEX_NOT_ALLOWED',
                    'large table index must be concurrent: ' + table
                )
            base = table_dep(table_state)
            base |= state.availability_for(table, columns)
            built = T.build_create_index(
                cid, table, change['name'], columns,
                change['concurrently'], base
            )
            emit_many(built)
            state.record_references(
                table, columns, [built[0]['id'], built[1]['id']]
            )

        elif ctype == 'add_foreign_key':
            table = change['table']
            columns = change['columns']
            ref_table = change['ref_table']
            ref_columns = change['ref_columns']
            local_state = state.require_table(table)
            for column in columns:
                state.require_column(table, column)
            ref_state = state.require_table(ref_table)
            for column in ref_columns:
                state.require_column(ref_table, column)
            base = table_dep(local_state) | table_dep(ref_state)
            base |= state.availability_for(table, columns)
            base |= state.availability_for(ref_table, ref_columns)
            built = T.build_add_foreign_key(
                cid, table, change['name'], columns,
                ref_table, ref_columns, base
            )
            emit_many(built)
            ids = [built[0]['id'], built[1]['id']]
            state.record_references(table, columns, ids)
            state.record_references(ref_table, ref_columns, ids)

        elif ctype == 'drop_column':
            table = change['table']
            column = change['column']
            table_state = state.require_table(table)
            column_state = state.require_column(table, column)
            base = table_dep(table_state)
            if column_state.availability:
                base.add(column_state.availability)
            refs = set(column_state.refs)
            built = T.build_drop_column(cid, table, column, base, refs)
            emit_many(built)
            state.remove_column(table, column)

        elif ctype == 'rename_column':
            table = change['table']
            old_name = change['from']
            new_name = change['to']
            table_state = state.require_table(table)
            old_state = state.require_column(table, old_name)
            if new_name in table_state.columns:
                raise DomainError(
                    'INVALID_REQUEST',
                    'rename target already exists: ' + table + '.' + new_name
                )
            base = table_dep(table_state)
            if old_state.availability:
                base.add(old_state.availability)
            old_refs = set(old_state.refs)
            built = T.build_rename_column(
                cid, table, old_name, new_name, base, old_refs
            )
            emit_many(built)
            internal_ids = [task['id'] for task in built]
            switch_id = built[3]['id']
            new_refs = set(old_refs) | set(internal_ids)
            del table_state.columns[old_name]
            table_state.columns[new_name] = ColumnState(
                availability=switch_id,
                refs=new_refs
            )

        else:
            raise DomainError('INVALID_REQUEST', 'unsupported change type')

    return assemble_output(request['database'], tasks)
