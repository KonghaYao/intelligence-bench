import copy
import os

from .common import (
    LakePlanError,
    apply_table_step,
    atomic_write_json,
    check_compatibility,
    initial_reader_types,
    initial_table_states,
    load_json,
)


def _step_order(steps):
    upgrades = sorted(
        [step for step in steps if step.get("kind") == "reader_upgrade"],
        key=lambda step: step.get("id", ""),
    )
    tables = sorted(
        [step for step in steps if step.get("kind") != "reader_upgrade"],
        key=lambda step: step.get("id", ""),
    )
    return upgrades + tables


def run_next(evolution, catalog, state_path, out_path):
    if not isinstance(evolution, dict):
        raise LakePlanError("INVALID_PLAN", "evolution must be an object")
    versions = evolution.get("versions")
    if not isinstance(versions, list) or not versions:
        raise LakePlanError("INVALID_PLAN", "evolution.versions must be a non-empty array")

    version_names = []
    for entry in versions:
        if not isinstance(entry, dict) or not isinstance(entry.get("version"), str):
            raise LakePlanError("INVALID_PLAN", "invalid evolution version entry")
        if not isinstance(entry.get("steps"), list):
            raise LakePlanError("INVALID_PLAN", f"steps for version {entry.get('version')} must be an array")
        version_names.append(entry["version"])
    if len(set(version_names)) != len(version_names):
        raise LakePlanError("INVALID_PLAN", "duplicate version names in evolution")

    table_states = initial_table_states(catalog)
    reader_types_list = initial_reader_types(catalog)
    reader_types = {reader: set(types) for reader, types in reader_types_list.items()}

    applied_version = None
    state_exists = os.path.exists(state_path)
    state_data = None

    if state_exists:
        state_data = load_json(state_path)
        if not isinstance(state_data, dict):
            raise LakePlanError("INVALID_INPUT", "state must be an object")
        applied_version = state_data.get("applied_version")
        if applied_version is not None:
            if "table_states" not in state_data or not isinstance(state_data["table_states"], dict):
                raise LakePlanError("INVALID_INPUT", "state.table_states is missing or invalid")
            if "reader_types" not in state_data or not isinstance(state_data["reader_types"], dict):
                raise LakePlanError("INVALID_INPUT", "state.reader_types is missing or invalid")

            table_states = copy.deepcopy(state_data["table_states"])
            reader_types = {}
            for reader, supported in state_data["reader_types"].items():
                if not isinstance(supported, list):
                    raise LakePlanError("INVALID_INPUT", "state reader supported_types must be arrays")
                reader_types[reader] = set(supported)
            for reader in catalog["readers"]:
                reader_types.setdefault(reader, set())

    current_checks = None
    if applied_version is not None:
        current_checks = check_compatibility(catalog, table_states, reader_types)

    if applied_version is None:
        applied_index = -1
    else:
        try:
            applied_index = version_names.index(applied_version)
        except ValueError:
            raise LakePlanError("INVALID_INPUT", f"state applied_version {applied_version} is not in evolution")

    if applied_index == len(versions) - 1:
        last_entry = versions[applied_index]
        ordered = _step_order(last_entry["steps"])
        checks = current_checks
        if checks is None:
            checks = check_compatibility(catalog, table_states, reader_types)
        result = {
            "version": applied_version,
            "applied_steps": [step["id"] for step in ordered],
            "table_states": copy.deepcopy(table_states),
            "checks": checks,
            "status": "COMPLETE",
        }
        atomic_write_json(out_path, result)
        return

    next_index = applied_index + 1
    entry = versions[next_index]
    version_name = entry["version"]
    ordered = _step_order(entry["steps"])

    applied_steps = []
    for step in ordered:
        kind = step.get("kind")
        if kind == "reader_upgrade":
            reader = step.get("reader")
            add_type = step.get("add_type")
            if reader not in catalog["readers"]:
                raise LakePlanError("UNKNOWN_READER", f"unknown reader {reader}")
            if not isinstance(add_type, str) or not add_type:
                raise LakePlanError("INVALID_PLAN", "reader upgrade requires add_type")
            reader_types.setdefault(reader, set()).add(add_type)
            applied_steps.append(step["id"])
        else:
            apply_table_step(step, table_states)
            applied_steps.append(step["id"])

    checks = check_compatibility(catalog, table_states, reader_types)
    status = "COMPLETE" if next_index == len(versions) - 1 else "RUNNING"

    result = {
        "version": version_name,
        "applied_steps": applied_steps,
        "table_states": copy.deepcopy(table_states),
        "checks": checks,
        "status": status,
    }

    reader_types_json = {
        reader: sorted(reader_types.get(reader, set()))
        for reader in sorted(catalog["readers"].keys())
    }

    new_state = {
        "applied_version": version_name,
        "table_states": table_states,
        "reader_types": reader_types_json,
        "checkpoint": f"lake-{version_name}",
    }

    atomic_write_json(state_path, new_state)
    atomic_write_json(out_path, result)
