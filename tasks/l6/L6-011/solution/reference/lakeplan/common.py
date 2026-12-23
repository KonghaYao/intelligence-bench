import copy
import json
import os
import tempfile


class LakePlanError(Exception):
    def __init__(self, code, message=""):
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self):
        if self.message:
            return f"{self.code}: {self.message}"
        return self.code


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        raise LakePlanError("INVALID_INPUT", f"cannot read JSON file {path}: {exc}")


def json_text(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def atomic_write_json(path, obj):
    text = json_text(obj)
    target = os.path.abspath(path)
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".lakeplan-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_str(value):
    return isinstance(value, str) and value != ""


def validate_catalog(catalog):
    if not isinstance(catalog, dict):
        raise LakePlanError("INVALID_INPUT", "catalog must be an object")

    readers = catalog.get("readers")
    if not isinstance(readers, dict):
        raise LakePlanError("INVALID_INPUT", "catalog.readers must be an object")

    for reader_name, supported in readers.items():
        if not _is_nonempty_str(reader_name):
            raise LakePlanError("INVALID_INPUT", "reader name must be a non-empty string")
        if not isinstance(supported, list):
            raise LakePlanError("INVALID_INPUT", f"supported_types for {reader_name} must be an array")
        for type_name in supported:
            if not _is_nonempty_str(type_name):
                raise LakePlanError("INVALID_INPUT", f"supported type for {reader_name} must be a non-empty string")

    tables = catalog.get("tables")
    if not isinstance(tables, list) or not tables:
        raise LakePlanError("INVALID_INPUT", "catalog.tables must be a non-empty array")

    seen_tables = set()
    for table in tables:
        if not isinstance(table, dict):
            raise LakePlanError("INVALID_INPUT", "table entry must be an object")
        table_name = table.get("name")
        if not _is_nonempty_str(table_name):
            raise LakePlanError("INVALID_INPUT", "table.name must be a non-empty string")
        if table_name in seen_tables:
            raise LakePlanError("INVALID_INPUT", f"duplicate table name: {table_name}")
        seen_tables.add(table_name)

        columns = table.get("columns")
        if not isinstance(columns, list) or not columns:
            raise LakePlanError("INVALID_INPUT", f"table {table_name} columns must be a non-empty array")
        seen_columns = set()
        for column in columns:
            if not isinstance(column, dict):
                raise LakePlanError("INVALID_INPUT", f"column in table {table_name} must be an object")
            column_name = column.get("name")
            type_name = column.get("type")
            nullable = column.get("nullable")
            if not _is_nonempty_str(column_name):
                raise LakePlanError("INVALID_INPUT", f"column name in table {table_name} must be non-empty")
            if column_name in seen_columns:
                raise LakePlanError("INVALID_INPUT", f"duplicate column {column_name} in table {table_name}")
            seen_columns.add(column_name)
            if not _is_nonempty_str(type_name):
                raise LakePlanError("INVALID_INPUT", f"column type for {table_name}.{column_name} must be non-empty")
            if not isinstance(nullable, bool):
                raise LakePlanError("INVALID_INPUT", f"nullable for {table_name}.{column_name} must be boolean")

        table_readers = table.get("readers")
        if not isinstance(table_readers, list):
            raise LakePlanError("INVALID_INPUT", f"readers for table {table_name} must be an array")
        for reader_name in table_readers:
            if not _is_nonempty_str(reader_name):
                raise LakePlanError("INVALID_INPUT", f"reader name for table {table_name} must be non-empty")
            if reader_name not in readers:
                raise LakePlanError("UNKNOWN_READER", f"table {table_name} references unknown reader {reader_name}")


def validate_policy(policy):
    if not isinstance(policy, dict):
        raise LakePlanError("INVALID_INPUT", "policy must be an object")

    versions = policy.get("versions")
    if not isinstance(versions, list) or not versions:
        raise LakePlanError("INVALID_INPUT", "policy.versions must be a non-empty array")
    seen_versions = set()
    for version in versions:
        if not _is_nonempty_str(version):
            raise LakePlanError("INVALID_INPUT", "version name must be a non-empty string")
        if version in seen_versions:
            raise LakePlanError("INVALID_INPUT", f"duplicate version name: {version}")
        seen_versions.add(version)

    capacity = policy.get("window_capacity")
    if not _is_int(capacity) or capacity <= 0:
        raise LakePlanError("INVALID_INPUT", "window_capacity must be a positive integer")

    compat = policy.get("min_compat_window")
    if not _is_int(compat) or compat <= 0:
        raise LakePlanError("INVALID_INPUT", "min_compat_window must be a positive integer")

    changes = policy.get("changes")
    if not isinstance(changes, list) or not changes:
        raise LakePlanError("INVALID_INPUT", "policy.changes must be a non-empty array")

    seen_changes = set()
    for change in changes:
        if not isinstance(change, dict):
            raise LakePlanError("INVALID_INPUT", "change entry must be an object")
        change_id = change.get("id")
        table = change.get("table")
        op = change.get("op")
        if not _is_nonempty_str(change_id):
            raise LakePlanError("INVALID_INPUT", "change.id must be a non-empty string")
        if change_id in seen_changes:
            raise LakePlanError("INVALID_INPUT", f"duplicate change id: {change_id}")
        seen_changes.add(change_id)
        if not _is_nonempty_str(table):
            raise LakePlanError("INVALID_INPUT", f"change {change_id} table must be non-empty")
        if op not in ("add", "drop", "rename"):
            raise LakePlanError("INVALID_INPUT", f"change {change_id} has invalid op")

        if op == "add":
            if not _is_nonempty_str(change.get("column")):
                raise LakePlanError("INVALID_INPUT", f"add change {change_id} requires column")
            if not _is_nonempty_str(change.get("type")):
                raise LakePlanError("INVALID_INPUT", f"add change {change_id} requires type")
            if not isinstance(change.get("nullable"), bool):
                raise LakePlanError("INVALID_INPUT", f"add change {change_id} requires boolean nullable")
        elif op == "drop":
            if not _is_nonempty_str(change.get("column")):
                raise LakePlanError("INVALID_INPUT", f"drop change {change_id} requires column")
        else:
            if not _is_nonempty_str(change.get("from")):
                raise LakePlanError("INVALID_INPUT", f"rename change {change_id} requires from")
            if not _is_nonempty_str(change.get("to")):
                raise LakePlanError("INVALID_INPUT", f"rename change {change_id} requires to")
            if not _is_nonempty_str(change.get("type")):
                raise LakePlanError("INVALID_INPUT", f"rename change {change_id} requires type")

    upgrades = policy.get("reader_upgrades", [])
    if not isinstance(upgrades, list):
        raise LakePlanError("INVALID_INPUT", "policy.reader_upgrades must be an array")

    seen_upgrades = set()
    for upgrade in upgrades:
        if not isinstance(upgrade, dict):
            raise LakePlanError("INVALID_INPUT", "reader upgrade entry must be an object")
        upgrade_id = upgrade.get("id")
        reader = upgrade.get("reader")
        add_type = upgrade.get("add_type")
        if not _is_nonempty_str(upgrade_id):
            raise LakePlanError("INVALID_INPUT", "reader upgrade id must be non-empty")
        if upgrade_id in seen_upgrades:
            raise LakePlanError("INVALID_INPUT", f"duplicate reader upgrade id: {upgrade_id}")
        seen_upgrades.add(upgrade_id)
        if not _is_nonempty_str(reader):
            raise LakePlanError("INVALID_INPUT", f"reader upgrade {upgrade_id} reader must be non-empty")
        if not _is_nonempty_str(add_type):
            raise LakePlanError("INVALID_INPUT", f"reader upgrade {upgrade_id} add_type must be non-empty")


def initial_table_states(catalog):
    states = {}
    for table in catalog["tables"]:
        columns = {}
        for column in table["columns"]:
            name = column["name"]
            columns[name] = {
                "name": name,
                "type": column["type"],
                "nullable": column["nullable"],
                "deprecated": False,
                "backfilled": False,
            }
        states[table["name"]] = columns
    return states


def initial_reader_types(catalog):
    return {
        reader: sorted(set(types))
        for reader, types in catalog["readers"].items()
    }


def apply_table_step(task, table_states):
    kind = task.get("kind")
    table = task.get("table")

    if kind == "reader_upgrade":
        raise LakePlanError("INVALID_PLAN", "reader upgrade cannot be applied as a table step")
    if table not in table_states:
        raise LakePlanError("COLUMN_NOT_FOUND", f"unknown table {table}")

    columns = table_states[table]

    if kind == "expand":
        if "to" in task:
            new_name = task.get("to")
            type_name = task.get("type")
            if new_name in columns:
                raise LakePlanError("COLUMN_CONFLICT", f"column {table}.{new_name} already exists")
            columns[new_name] = {
                "name": new_name,
                "type": type_name,
                "nullable": True,
                "deprecated": False,
                "backfilled": False,
            }
        else:
            column_name = task.get("column")
            type_name = task.get("type")
            if column_name in columns:
                raise LakePlanError("COLUMN_CONFLICT", f"column {table}.{column_name} already exists")
            columns[column_name] = {
                "name": column_name,
                "type": type_name,
                "nullable": True,
                "deprecated": False,
                "backfilled": False,
            }
        return

    if kind == "deprecate":
        column_name = task.get("column")
        if column_name not in columns:
            raise LakePlanError("COLUMN_NOT_FOUND", f"column {table}.{column_name} does not exist")
        columns[column_name]["deprecated"] = True
        return

    if kind == "backfill":
        column_name = task.get("to")
        if column_name not in columns:
            raise LakePlanError("COLUMN_NOT_FOUND", f"column {table}.{column_name} does not exist")
        columns[column_name]["backfilled"] = True
        return

    if kind == "contract":
        if "to" in task:
            old_name = task.get("from")
            new_name = task.get("to")
            if old_name not in columns:
                raise LakePlanError("COLUMN_NOT_FOUND", f"column {table}.{old_name} does not exist")
            if new_name not in columns:
                raise LakePlanError("COLUMN_NOT_FOUND", f"column {table}.{new_name} does not exist")
            del columns[old_name]
            columns[new_name]["nullable"] = False
        else:
            column_name = task.get("column")
            if column_name not in columns:
                raise LakePlanError("COLUMN_NOT_FOUND", f"column {table}.{column_name} does not exist")
            del columns[column_name]
        return

    raise LakePlanError("INVALID_PLAN", f"unknown table step kind: {kind}")


def check_compatibility(catalog, table_states, reader_types):
    checks = []
    for table in sorted(catalog["tables"], key=lambda item: item["name"]):
        table_name = table["name"]
        columns = table_states.get(table_name, {})
        required = sorted({column["type"] for column in columns.values()})
        for reader_name in sorted(set(table["readers"])):
            supported = reader_types.get(reader_name, set())
            if not isinstance(supported, (set, list, tuple)):
                supported = set()
            supported_set = set(supported)
            missing = [type_name for type_name in required if type_name not in supported_set]
            checks.append({
                "table": table_name,
                "reader": reader_name,
                "required_types": required,
                "supported_types": sorted(supported_set),
                "ok": len(missing) == 0,
            })
            if missing:
                raise LakePlanError(
                    "INCOMPATIBLE_READER",
                    f"reader {reader_name} does not support {', '.join(missing)} required by table {table_name}",
                )
    return checks
