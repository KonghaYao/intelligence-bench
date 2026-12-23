import json
import os

from .errors import PlanValidationError, RolloutError
from .io_utils import atomic_write_json
from .validator import validate_plan_data


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as error:
        raise RolloutError("cannot read state file: " + str(error))


def _is_int(value):
    return type(value) is int


def _initial_current_versions(plan):
    clients = plan["metadata"]["fleet"]["clients"]
    result = {}
    for client in sorted(clients, key=lambda item: item["id"]):
        result[client["id"]] = client["version"]
    return result


def _load_state(path, plan):
    if not os.path.exists(path):
        return {
            "executed_windows": [],
            "current_versions": _initial_current_versions(plan),
            "supported_history": [],
            "events": [],
        }

    state = _read_json(path)
    if not isinstance(state, dict):
        raise RolloutError("state must be a JSON object")
    for field in ("executed_windows", "current_versions", "supported_history", "events"):
        if field not in state:
            raise RolloutError("state is missing field " + field)

    executed = state.get("executed_windows")
    if not isinstance(executed, list):
        raise RolloutError("state.executed_windows must be an array")
    for value in executed:
        if not _is_int(value):
            raise RolloutError("state.executed_windows contains a non-integer")
    if executed != list(range(1, len(executed) + 1)):
        raise RolloutError("state executed windows are not consecutive")

    current_versions = state.get("current_versions")
    if not isinstance(current_versions, dict):
        raise RolloutError("state.current_versions must be an object")
    supported_history = state.get("supported_history")
    if not isinstance(supported_history, list):
        raise RolloutError("state.supported_history must be an array")
    events = state.get("events")
    if not isinstance(events, list):
        raise RolloutError("state.events must be an array")
    if len(supported_history) != len(executed) or len(events) != len(executed):
        raise RolloutError("state history lengths are inconsistent")

    expected_clients = set(_initial_current_versions(plan).keys())
    if set(current_versions.keys()) != expected_clients:
        raise RolloutError("state client set does not match plan")
    return state


def execute_rollout(plan, state_path, window_number, out_path):
    try:
        validate_plan_data(plan)
    except PlanValidationError as error:
        raise RolloutError("plan is invalid: " + str(error))

    windows = plan.get("windows")
    if not isinstance(windows, list) or not windows:
        raise RolloutError("plan has no windows")
    if not _is_int(window_number) or window_number < 1 or window_number > len(windows):
        raise RolloutError("window number is out of range")

    state = _load_state(state_path, plan)
    executed = state["executed_windows"]

    if window_number in executed:
        recorded = None
        for event in state["events"]:
            if isinstance(event, dict) and event.get("window") == window_number:
                recorded = event
                break
        if recorded is None:
            raise RolloutError("recorded event is missing for executed window")
        atomic_write_json(out_path, recorded)
        return recorded

    expected_next = len(executed) + 1
    if window_number != expected_next:
        raise RolloutError(
            "window " + str(window_number) + " cannot run before window " + str(expected_next)
        )

    plan_window = windows[window_number - 1]
    upgrades = plan_window.get("upgrades")
    if not isinstance(upgrades, list):
        raise RolloutError("plan window upgrades are invalid")

    current_versions = dict(state["current_versions"])
    for upgrade in upgrades:
        client_id = upgrade["client"]
        from_version = upgrade["from"]
        to_version = upgrade["to"]
        if client_id not in current_versions:
            raise RolloutError("upgrade references unknown client " + str(client_id))
        if current_versions[client_id] != from_version:
            raise RolloutError("state version mismatch for client " + client_id)
        current_versions[client_id] = to_version

    versions_after = {}
    for client_id in sorted(current_versions.keys()):
        versions_after[client_id] = current_versions[client_id]

    status = "COMPLETE" if window_number == len(windows) else "RUNNING"
    event = {
        "window": window_number,
        "applied_upgrades": upgrades,
        "versions_after": versions_after,
        "supported": list(plan_window.get("supported", [])),
        "status": status,
    }

    state["executed_windows"] = list(executed) + [window_number]
    state["current_versions"] = versions_after
    state["supported_history"] = list(state["supported_history"]) + [{
        "window": window_number,
        "supported": list(plan_window.get("supported", [])),
    }]
    state["events"] = list(state["events"]) + [event]

    atomic_write_json(state_path, state)
    atomic_write_json(out_path, event)
    return event
