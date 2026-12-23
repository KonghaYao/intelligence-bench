from .errors import DomainError


def q(name):
    return '"' + name.replace('"', '""') + '"'


def lit(value):
    return "'" + str(value).replace("'", "''") + "'"


def expr_sql(value):
    if isinstance(value, bool):
        return 'TRUE' if value else 'FALSE'
    return str(value)


def task_id(phase, change_id, suffix):
    return phase + ':' + change_id + ':' + suffix


def make_task(tid, change_id, ttype, phase, lock_mode, deps,
              statement, down_statement, verification):
    if not statement or not down_statement or not verification:
        raise DomainError('INVALID_REQUEST', 'task text must not be empty')
    return {
        'id': tid,
        'change_id': change_id,
        'type': ttype,
        'phase': phase,
        'lock_mode': lock_mode,
        'depends_on': sorted(set(deps or [])),
        'statement': statement,
        'down_statement': down_statement,
        'verification': verification
    }


def build_create_table(change_id, table, columns, deps):
    tid = task_id('expand', change_id, 'create')
    definitions = ', '.join(q(column) + ' TEXT' for column in columns)
    statement = 'CREATE TABLE ' + q(table) + ' (' + definitions + ');'
    down = 'DROP TABLE IF EXISTS ' + q(table) + ';'
    verification = (
        'SELECT COUNT(*) FROM information_schema.tables WHERE table_name = '
        + lit(table) + '; -- expected 1'
    )
    return [make_task(
        tid, change_id, 'create_table', 'expand', 'short', deps,
        statement, down, verification
    )]


def build_add_nullable(change_id, table, column, default, deps):
    tid = task_id('expand', change_id, 'add')
    statement = 'ALTER TABLE ' + q(table) + ' ADD COLUMN ' + q(column) + ' TEXT'
    if default is not None:
        statement += ' DEFAULT ' + expr_sql(default)
    statement += ';'
    down = 'ALTER TABLE ' + q(table) + ' DROP COLUMN ' + q(column) + ';'
    verification = (
        'SELECT COUNT(*) FROM information_schema.columns WHERE table_name = '
        + lit(table) + ' AND column_name = ' + lit(column) + '; -- expected 1'
    )
    return [make_task(
        tid, change_id, 'add_column', 'expand', 'short', deps,
        statement, down, verification
    )]


def build_add_non_nullable(change_id, table, column, backfill, default, base_deps):
    add_tid = task_id('expand', change_id, 'add-nullable')
    add_statement = 'ALTER TABLE ' + q(table) + ' ADD COLUMN ' + q(column) + ' TEXT'
    if default is not None:
        add_statement += ' DEFAULT ' + expr_sql(default)
    add_statement += ';'
    add_down = 'ALTER TABLE ' + q(table) + ' DROP COLUMN ' + q(column) + ';'
    add_verification = (
        'SELECT COUNT(*) FROM information_schema.columns WHERE table_name = '
        + lit(table) + ' AND column_name = ' + lit(column) + '; -- expected 1'
    )
    add_task = make_task(
        add_tid, change_id, 'add_column_nullable', 'expand', 'short', base_deps,
        add_statement, add_down, add_verification
    )

    backfill_tid = task_id('migrate', change_id, 'backfill')
    backfill_statement = (
        'UPDATE ' + q(table) + ' SET ' + q(column) + ' = ' + expr_sql(backfill)
        + ' WHERE ' + q(column) + ' IS NULL;'
    )
    backfill_down = (
        'UPDATE ' + q(table) + ' SET ' + q(column) + ' = NULL WHERE '
        + q(column) + ' IS NOT NULL;'
    )
    backfill_verification = (
        'SELECT COUNT(*) FROM ' + q(table) + ' WHERE ' + q(column)
        + ' IS NULL; -- expected 0'
    )
    backfill_task = make_task(
        backfill_tid, change_id, 'backfill_column', 'migrate', 'none',
        {add_tid}, backfill_statement, backfill_down, backfill_verification
    )

    set_tid = task_id('contract', change_id, 'set-not-null')
    set_statement = (
        'ALTER TABLE ' + q(table) + ' ALTER COLUMN ' + q(column)
        + ' SET NOT NULL;'
    )
    set_down = (
        'ALTER TABLE ' + q(table) + ' ALTER COLUMN ' + q(column)
        + ' DROP NOT NULL;'
    )
    set_verification = (
        'SELECT COUNT(*) FROM information_schema.columns WHERE table_name = '
        + lit(table) + ' AND column_name = ' + lit(column)
        + " AND is_nullable = 'NO'; -- expected 1"
    )
    set_task = make_task(
        set_tid, change_id, 'set_not_null', 'contract', 'exclusive',
        {backfill_tid, add_tid}, set_statement, set_down, set_verification
    )
    return [add_task, backfill_task, set_task]


def build_create_index(change_id, table, name, columns, concurrently, base_deps):
    create_tid = task_id('expand', change_id, 'create-index')
    col_sql = ', '.join(q(column) for column in columns)
    if concurrently:
        statement = (
            'CREATE INDEX CONCURRENTLY ' + q(name) + ' ON ' + q(table)
            + ' (' + col_sql + ');'
        )
        lock_mode = 'none'
        down = 'DROP INDEX CONCURRENTLY ' + q(name) + ';'
    else:
        statement = 'CREATE INDEX ' + q(name) + ' ON ' + q(table) + ' (' + col_sql + ');'
        lock_mode = 'short'
        down = 'DROP INDEX ' + q(name) + ';'
    create_verification = (
        'SELECT COUNT(*) FROM pg_indexes WHERE indexname = ' + lit(name)
        + '; -- expected 1'
    )
    create_task = make_task(
        create_tid, change_id, 'create_index', 'expand', lock_mode, base_deps,
        statement, down, create_verification
    )

    validate_tid = task_id('migrate', change_id, 'validate-index')
    regclass = lit('"' + name + '"')
    validate_sql = (
        'SELECT COUNT(*) FROM pg_index WHERE indexrelid = ' + regclass
        + '::regclass AND indisvalid;'
    )
    validate_verification = validate_sql + ' -- expected 1'
    validate_task = make_task(
        validate_tid, change_id, 'validate_index', 'migrate', 'short',
        {create_tid} | set(base_deps), validate_sql,
        'SELECT 1; -- validation is read-only', validate_verification
    )
    return [create_task, validate_task]


def build_add_foreign_key(change_id, table, name, columns, ref_table,
                          ref_columns, base_deps):
    add_tid = task_id('expand', change_id, 'add-fk-not-valid')
    local_sql = ', '.join(q(column) for column in columns)
    ref_sql = ', '.join(q(column) for column in ref_columns)
    statement = (
        'ALTER TABLE ' + q(table) + ' ADD CONSTRAINT ' + q(name)
        + ' FOREIGN KEY (' + local_sql + ') REFERENCES ' + q(ref_table)
        + ' (' + ref_sql + ') NOT VALID;'
    )
    down = 'ALTER TABLE ' + q(table) + ' DROP CONSTRAINT ' + q(name) + ';'
    table_reg = lit('"' + table + '"')
    add_verification = (
        'SELECT COUNT(*) FROM pg_constraint WHERE conname = ' + lit(name)
        + ' AND conrelid = ' + table_reg + '::regclass AND NOT convalidated; -- expected 1'
    )
    add_task = make_task(
        add_tid, change_id, 'add_foreign_key_not_valid', 'expand', 'short',
        base_deps, statement, down, add_verification
    )

    validate_tid = task_id('migrate', change_id, 'validate-fk')
    validate_statement = (
        'ALTER TABLE ' + q(table) + ' VALIDATE CONSTRAINT ' + q(name) + ';'
    )
    validate_verification = (
        'SELECT COUNT(*) FROM pg_constraint WHERE conname = ' + lit(name)
        + ' AND conrelid = ' + table_reg + '::regclass AND convalidated; -- expected 1'
    )
    validate_task = make_task(
        validate_tid, change_id, 'validate_foreign_key', 'migrate', 'short',
        {add_tid} | set(base_deps), validate_statement,
        'SELECT 1; -- validation is read-only', validate_verification
    )
    return [add_task, validate_task]


def build_drop_column(change_id, table, column, base_deps, reference_deps):
    remove_tid = task_id('migrate', change_id, 'remove-code-refs')
    remove_statement = (
        'SELECT 1 /* remove application references to ' + table + '.' + column + ' */;'
    )
    remove_verification = (
        'SELECT COUNT(*) FROM information_schema.columns WHERE table_name = '
        + lit(table) + ' AND column_name = ' + lit(column) + '; -- expected 1 until contract'
    )
    remove_task = make_task(
        remove_tid, change_id, 'remove_code_references', 'migrate', 'none',
        base_deps, remove_statement,
        'SELECT 1; -- restore application references if required',
        remove_verification
    )

    drop_tid = task_id('contract', change_id, 'drop-column')
    drop_statement = 'ALTER TABLE ' + q(table) + ' DROP COLUMN ' + q(column) + ';'
    drop_down = 'ALTER TABLE ' + q(table) + ' ADD COLUMN ' + q(column) + ' TEXT;'
    drop_verification = (
        'SELECT COUNT(*) FROM information_schema.columns WHERE table_name = '
        + lit(table) + ' AND column_name = ' + lit(column) + '; -- expected 0'
    )
    drop_deps = {remove_tid} | set(base_deps) | set(reference_deps)
    drop_task = make_task(
        drop_tid, change_id, 'drop_column', 'contract', 'exclusive',
        drop_deps, drop_statement, drop_down, drop_verification
    )
    return [remove_task, drop_task]


def build_rename_column(change_id, table, old_name, new_name,
                        base_deps, old_refs):
    add_tid = task_id('expand', change_id, 'add-new')
    add_statement = 'ALTER TABLE ' + q(table) + ' ADD COLUMN ' + q(new_name) + ' TEXT;'
    add_down = 'ALTER TABLE ' + q(table) + ' DROP COLUMN ' + q(new_name) + ';'
    add_verification = (
        'SELECT COUNT(*) FROM information_schema.columns WHERE table_name = '
        + lit(table) + ' AND column_name = ' + lit(new_name) + '; -- expected 1'
    )
    add_task = make_task(
        add_tid, change_id, 'rename_add_new', 'expand', 'short', base_deps,
        add_statement, add_down, add_verification
    )

    dual_tid = task_id('migrate', change_id, 'dual-write')
    dual_statement = (
        'SELECT 1 /* enable dual writes for ' + table + '.' + old_name
        + ' and ' + table + '.' + new_name + ' */;'
    )
    dual_verification = 'SELECT COUNT(*) FROM ' + q(table) + '; -- dual-write deployment check'
    dual_task = make_task(
        dual_tid, change_id, 'dual_write', 'migrate', 'none',
        {add_tid} | set(base_deps), dual_statement,
        'SELECT 1; -- disable dual writes', dual_verification
    )

    backfill_tid = task_id('migrate', change_id, 'backfill-new')
    backfill_statement = (
        'UPDATE ' + q(table) + ' SET ' + q(new_name) + ' = ' + q(old_name)
        + ' WHERE ' + q(new_name) + ' IS NULL;'
    )
    backfill_down = 'UPDATE ' + q(table) + ' SET ' + q(new_name) + ' = NULL;'
    backfill_verification = (
        'SELECT COUNT(*) FROM ' + q(table) + ' WHERE ' + q(new_name)
        + ' IS NULL; -- expected 0'
    )
    backfill_task = make_task(
        backfill_tid, change_id, 'backfill_new_column', 'migrate', 'none',
        {dual_tid} | set(base_deps), backfill_statement,
        backfill_down, backfill_verification
    )

    switch_tid = task_id('migrate', change_id, 'switch-reads')
    switch_statement = (
        'SELECT 1 /* switch reads from ' + table + '.' + old_name
        + ' to ' + table + '.' + new_name + ' */;'
    )
    switch_verification = 'SELECT COUNT(*) FROM ' + q(table) + '; -- read-switch check'
    switch_task = make_task(
        switch_tid, change_id, 'switch_reads', 'migrate', 'none',
        {backfill_tid} | set(base_deps), switch_statement,
        'SELECT 1; -- restore previous read path', switch_verification
    )

    drop_tid = task_id('contract', change_id, 'drop-old')
    drop_statement = 'ALTER TABLE ' + q(table) + ' DROP COLUMN ' + q(old_name) + ';'
    drop_down = 'ALTER TABLE ' + q(table) + ' ADD COLUMN ' + q(old_name) + ' TEXT;'
    drop_verification = (
        'SELECT COUNT(*) FROM information_schema.columns WHERE table_name = '
        + lit(table) + ' AND column_name = ' + lit(old_name) + '; -- expected 0'
    )
    drop_task = make_task(
        drop_tid, change_id, 'drop_old_column', 'contract', 'exclusive',
        {switch_tid} | set(base_deps) | set(old_refs),
        drop_statement, drop_down, drop_verification
    )
    return [add_task, dual_task, backfill_task, switch_task, drop_task]
