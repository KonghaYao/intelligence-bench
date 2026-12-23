import json
import os

from .errors import InvalidPlanError, InvalidStateError
from .io_utils import atomic_write_json, read_json
from .plan_validation import validate_plan

VALID_STATUSES = {"pending", "running", "completed", "failed", "blocked"}


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


class JsonlLogger:
    def __init__(self, path):
        absolute = os.path.abspath(path)
        os.makedirs(os.path.dirname(absolute), exist_ok=True)
        self._handle = open(absolute, "a", encoding="utf-8")

    def log(self, task_id, event, attempt, **extra):
        record = {"task": task_id, "event": event, "attempt": attempt}
        record.update(extra)
        self._handle.write(
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        )
        self._handle.flush()

    def close(self):
        self._handle.close()


def _load_state(path, plan_ids):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raw_tasks = {}
    else:
        try:
            data = read_json(path)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidStateError("cannot read state: %s" % exc)

        if data == {}:
            raw_tasks = {}
        elif isinstance(data, dict) and "tasks" in data:
            raw_tasks = data["tasks"]
        elif isinstance(data, dict) and data and all(
            key in plan_ids and isinstance(value, dict)
            for key, value in data.items()
        ):
            raw_tasks = data
        else:
            raise InvalidStateError("state must contain a tasks object")

        if not isinstance(raw_tasks, dict):
            raise InvalidStateError("state tasks must be an object")

    normalized = {}
    for task_id in plan_ids:
        existing = raw_tasks.get(task_id)
        if existing is None:
            normalized[task_id] = {"status": "pending", "attempts": 0}
            continue

        if not isinstance(existing, dict):
            raise InvalidStateError("state entry for %s must be an object" % task_id)

        status = existing.get("status")
        if status not in VALID_STATUSES:
            raise InvalidStateError(
                "state entry for %s has invalid status" % task_id
            )

        attempts = existing.get("attempts", 0)
        if not _is_int(attempts) or attempts < 0:
            raise InvalidStateError(
                "state entry for %s has invalid attempts" % task_id
            )

        record = {"status": status, "attempts": attempts}
        if "error" in existing:
            record["error"] = existing["error"]
        normalized[task_id] = record

    return normalized


def _persist_state(path, state):
    atomic_write_json(path, {"tasks": state})


def run_plan(plan, state_path, log_path, fail_task=None):
    task_map, topological_order = validate_plan(plan)
    plan_ids = [task["id"] for task in plan["tasks"]]

    state = _load_state(state_path, plan_ids)
    _persist_state(state_path, state)

    logger = JsonlLogger(log_path)
    try:
        for task_id in topological_order:
            record = state[task_id]
            if record["status"] == "completed":
                continue

            task = task_map[task_id]
            blocked = False
            for dependency in task["depends_on"]:
                dependency_status = state[dependency]["status"]
                if dependency_status in ("failed", "blocked"):
                    blocked = True
                    break

            if blocked:
                record["status"] = "blocked"
                record.pop("error", None)
                _persist_state(state_path, state)
                logger.log(task_id, "blocked", record["attempts"])
                continue

            max_attempts = task["max_attempts"]
            simulated_failure = fail_task is not None and task_id == fail_task

            for attempt in range(1, max_attempts + 1):
                record["status"] = "running"
                record["attempts"] = attempt
                record.pop("error", None)
                _persist_state(state_path, state)

                event = "start" if attempt == 1 else "retry"
                logger.log(task_id, event, attempt)

                if simulated_failure:
                    if attempt < max_attempts:
                        continue

                    error_message = (
                        "simulated failure for task %s after %d attempts"
                        % (task_id, attempt)
                    )
                    record["status"] = "failed"
                    record["attempts"] = attempt
                    record["error"] = error_message
                    _persist_state(state_path, state)
                    logger.log(task_id, "failed", attempt, error=error_message)
                    break

                record["status"] = "completed"
                record["attempts"] = attempt
                record.pop("error", None)
                _persist_state(state_path, state)
                logger.log(task_id, "success", attempt)
                break
    finally:
        logger.close()

    for task_id in plan_ids:
        if state[task_id]["status"] in ("failed", "blocked"):
            return 3
    return 0
