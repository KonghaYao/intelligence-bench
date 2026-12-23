import copy

from synccore.contracts.errors import ConfigError

CURRENT_CONFIG_SCHEMA = 2

_FAULT_KEYS = (
    "fault_after_write_before_commit",
    "fault_after_write",
    "inject_fault_after",
    "fault_after_record",
    "fault_after",
)


def _positive_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        number = int(value)
        return number if number > 0 else None
    return None


def extract_fault_index(mapping):
    """Extract a fault injection record ordinal from a config mapping."""

    if not isinstance(mapping, dict):
        return None
    for key in _FAULT_KEYS:
        number = _positive_int(mapping.get(key))
        if number is not None:
            return number
    for nested_key in ("fault", "fault_injection"):
        nested = mapping.get(nested_key)
        if nested is None:
            continue
        if isinstance(nested, dict):
            for key in (
                "after_write_before_commit",
                "after_write",
                "after_record",
                "after_records",
                "after",
                "record",
                "at",
            ):
                number = _positive_int(nested.get(key))
                if number is not None:
                    return number
        else:
            number = _positive_int(nested)
            if number is not None:
                return number
    return None


def migrate_config(data):
    """Migrate a config dict to the current v2 schema.

    Migration is pure and repeatable. A v2 input is returned as an unmodified
    deep copy; serialization is deterministic at the CLI boundary.
    """

    if not isinstance(data, dict):
        raise ConfigError("config root must be a JSON object")
    version = data.get("schema_version", 1)
    try:
        version = int(version)
    except (TypeError, ValueError):
        raise ConfigError("schema_version must be an integer")

    if version == 1:
        return _migrate_v1_to_v2(data)
    if version == CURRENT_CONFIG_SCHEMA:
        result = copy.deepcopy(data)
        result["schema_version"] = CURRENT_CONFIG_SCHEMA
        return result
    raise ConfigError("unsupported config schema_version: %s" % version)


def _migrate_v1_to_v2(raw):
    task_id = raw.get("task_id")
    if task_id is None:
        task_id = raw.get("id")
    if task_id is None or str(task_id) == "":
        raise ConfigError("v1 config requires task_id")

    source_path = raw.get("source_path") or raw.get("source_file")
    if source_path is None:
        source_value = raw.get("source")
        if isinstance(source_value, str) and source_value.lower().endswith(
            (".json", ".jsonl", ".ndjson")
        ):
            source_path = source_value
    target_path = raw.get("target_path") or raw.get("target_file")
    if target_path is None:
        target_value = raw.get("target")
        if isinstance(target_value, str):
            target_path = target_value

    if not source_path:
        raise ConfigError("v1 config requires source_path")
    if not target_path:
        raise ConfigError("v1 config requires target_path")

    source_format = raw.get("source_format")
    if not source_format:
        lowered = str(source_path).lower()
        source_format = "jsonl" if lowered.endswith((".jsonl", ".ndjson")) else "json"

    source_options = {
        "path": source_path,
        "id_field": raw.get("id_field") or "id",
        "value_field": raw.get("value_field") or "value",
        "format": source_format,
    }
    target_options = {"path": target_path}

    options = {}
    fault_index = extract_fault_index(raw)
    if fault_index is not None:
        options["fault_after_write_before_commit"] = fault_index

    result = {
        "schema_version": 2,
        "task_id": str(task_id),
        "source": {
            "plugin": raw.get("source_plugin") or "local_file",
            "options": source_options,
        },
        "target": {
            "plugin": raw.get("target_plugin") or "local_target",
            "options": target_options,
        },
    }
    if options:
        result["options"] = options
    return result
