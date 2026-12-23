from dataclasses import dataclass, field
from typing import Dict, Optional, Set
from .errors import DomainError


@dataclass
class ColumnState:
    availability: Optional[str] = None
    refs: Set[str] = field(default_factory=set)


@dataclass
class TableState:
    name: str
    size_class: str
    columns: Dict[str, ColumnState] = field(default_factory=dict)
    create_task: Optional[str] = None


class SchemaState:
    def __init__(self, initial_tables):
        self.tables = {}
        for item in initial_tables:
            cols = {}
            for column in item['columns']:
                cols[column] = ColumnState()
            self.tables[item['name']] = TableState(
                name=item['name'],
                size_class=item['size_class'],
                columns=cols,
                create_task=None
            )

    def has_table(self, table):
        return table in self.tables

    def require_table(self, table):
        if table not in self.tables:
            raise DomainError('INVALID_REQUEST', 'unknown table: ' + table)
        return self.tables[table]

    def require_column(self, table, column):
        table_state = self.require_table(table)
        if column not in table_state.columns:
            raise DomainError('UNKNOWN_COLUMN', 'unknown column: ' + table + '.' + column)
        return table_state.columns[column]

    def availability_for(self, table, columns):
        self.require_table(table)
        deps = set()
        for column in columns:
            state = self.require_column(table, column)
            if state.availability:
                deps.add(state.availability)
        return deps

    def record_references(self, table, columns, task_ids):
        for column in columns:
            state = self.require_column(table, column)
            for task_id in task_ids:
                state.refs.add(task_id)

    def remove_column(self, table, column):
        table_state = self.require_table(table)
        if column not in table_state.columns:
            raise DomainError('UNKNOWN_COLUMN', 'unknown column: ' + table + '.' + column)
        del table_state.columns[column]
