import json
import os

from .common import (
    PlanValidationError,
    SimulationError,
    atomic_write_json,
    atomic_write_json_many,
    is_int,
    read_json,
)
from .validator import validate_plan_obj


def _load_plan(plan_path):
    try:
        plan = read_json(plan_path)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise PlanValidationError(f"cannot read plan: {exc}")
    validate_plan_obj(plan)
    return plan


def _load_state(state_path, current_version):
    if not os.path.exists(state_path):
        return {"completed_version": current_version, "checkpoints": {}}

    try:
        state = read_json(state_path)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SimulationError(f"cannot read state: {exc}")

    if not isinstance(state, dict):
        raise SimulationError("state must be a JSON object")

    completed_version = state.get("completed_version")
    if not is_int(completed_version):
        raise SimulationError("state.completed_version must be an integer")

    checkpoints = state.get("checkpoints", {})
    if not isinstance(checkpoints, dict):
        raise SimulationError("state.checkpoints must be an object")

    return state


def simulate(plan_path, state_path, report_path):
    plan = _load_plan(plan_path)

    current_version = plan["current_version"]
    target_version = plan["target_version"]
    releases_by_version = {
        release["version"]: release for release in plan["releases"]
    }

    state = _load_state(state_path, current_version)
    completed_version = state["completed_version"]
    checkpoints = state.get("checkpoints", {})

    if completed_version < current_version:
        raise SimulationError("state completed_version is before plan current_version")
    if completed_version > target_version:
        raise SimulationError("state completed_version is after plan target_version")

    if completed_version == target_version:
        checkpoint_name = f"cp-v{completed_version}"
        report = {
            "applied_version": completed_version,
            "items": [],
            "checkpoint": checkpoint_name,
            "status": "COMPLETE",
        }
        atomic_write_json(report_path, report)
        return report

    next_version = completed_version + 1
    release = releases_by_version.get(next_version)
    if release is None:
        raise SimulationError(f"plan has no release for version {next_version}")

    checkpoint = release["rollback_checkpoint"]
    if checkpoint in checkpoints:
        raise SimulationError(
            f"checkpoint {checkpoint!r} already exists while version {next_version} is incomplete"
        )

    updated_checkpoints = dict(checkpoints)
    updated_checkpoints[checkpoint] = {
        "version": next_version,
        "items": release["items"],
        "rollback_checkpoint": checkpoint,
    }

    updated_state = dict(state)
    updated_state["completed_version"] = next_version
    updated_state["checkpoints"] = updated_checkpoints

    status = "COMPLETE" if next_version == target_version else "RUNNING"
    report = {
        "applied_version": next_version,
        "items": release["items"],
        "checkpoint": checkpoint,
        "status": status,
    }

    atomic_write_json_many(
        [
            (state_path, updated_state),
            (report_path, report),
        ]
    )
    return report
