import copy
import json
import os
from pathlib import Path

from synccore.contracts.errors import StateSchemaError
from synccore.contracts.fsutil import atomic_write_text, locked_file

STATE_SCHEMA_VERSION = 1


def _default_task():
    return {
        "status": "pending",
        "checkpoint": {"position": 0, "last_key": None},
        "idempotency": {},
        "error": None,
    }


def _default_state():
    return {"schema_version": STATE_SCHEMA_VERSION, "tasks": {}}


class StateStore:
    """Atomic JSON state store supporting multiple independent tasks."""

    def __init__(self, path):
        raw = str(path)
        candidate = Path(raw)
        looks_like_dir = raw.endswith(os.sep) or (
            os.altsep is not None and raw.endswith(os.altsep)
        )
        if looks_like_dir or (candidate.exists() and candidate.is_dir()):
            candidate = candidate / "state.json"
        self.path = candidate
        self.lock_path = Path(str(self.path) + ".lock")

    def _load_unlocked(self):
        if not self.path.exists():
            return _default_state()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise StateSchemaError(
                "cannot parse state file %s: %s: %s"
                % (self.path, type(exc).__name__, exc)
            )
        if not isinstance(data, dict):
            raise StateSchemaError("state root must be a JSON object")
        version = data.get("schema_version")
        if version != STATE_SCHEMA_VERSION:
            raise StateSchemaError(
                "unsupported state schema_version: %r (expected %d)"
                % (version, STATE_SCHEMA_VERSION)
            )
        if not isinstance(data.get("tasks"), dict):
            raise StateSchemaError("state tasks must be an object")
        return data

    def _save_unlocked(self, data):
        text = json.dumps(
            data, ensure_ascii=False, sort_keys=True, indent=2
        ) + "\n"
        atomic_write_text(self.path, text)

    def _ensure_task(self, state, task_id):
        tasks = state.setdefault("tasks", {})
        task = tasks.get(task_id)
        if not isinstance(task, dict):
            task = _default_task()
            tasks[task_id] = task
        task.setdefault("status", "pending")
        if not isinstance(task.get("checkpoint"), dict):
            task["checkpoint"] = {"position": 0, "last_key": None}
        task.setdefault("checkpoint", {})
        task["checkpoint"].setdefault("position", 0)
        task["checkpoint"].setdefault("last_key", None)
        if not isinstance(task.get("idempotency"), dict):
            task["idempotency"] = {}
        task.setdefault("error", None)
        return task

    def get_task(self, task_id):
        with locked_file(self.lock_path):
            state = self._load_unlocked()
            task = state.get("tasks", {}).get(task_id)
            if not isinstance(task, dict):
                return copy.deepcopy(_default_task())
            result = copy.deepcopy(task)
            result.setdefault("status", "pending")
            result.setdefault("checkpoint", {"position": 0, "last_key": None})
            result.setdefault("idempotency", {})
            result.setdefault("error", None)
            return result

    def transition(self, task_id, status, error=None):
        with locked_file(self.lock_path):
            state = self._load_unlocked()
            task = self._ensure_task(state, task_id)
            task["status"] = status
            task["error"] = error
            self._save_unlocked(state)

    def commit_record(self, task_id, position, last_key, idempotency_key):
        with locked_file(self.lock_path):
            state = self._load_unlocked()
            task = self._ensure_task(state, task_id)
            task["checkpoint"] = {
                "position": int(position),
                "last_key": str(last_key),
            }
            task["idempotency"][str(idempotency_key)] = {
                "position": int(position),
                "last_key": str(last_key),
            }
            self._save_unlocked(state)
