"""Command-line interface for the offline task router."""

from __future__ import annotations

import argparse
import json
import math
import sys
from typing import Any

from .router import route_tasks


class InputError(Exception):
    """Raised when an input file is missing or malformed."""


_AGENT_FIELDS = (
    "id",
    "skills",
    "tools",
    "cost_per_task",
    "latency_ms",
    "max_tasks",
    "online",
)

_TASK_FIELDS = (
    "id",
    "required_skills",
    "required_tools",
    "priority",
    "max_cost",
    "max_latency_ms",
)


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return True


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_identifier(value: Any) -> bool:
    return isinstance(value, str) or _is_integer(value)


def _load_json(path: str, label: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except OSError as exc:
        raise InputError(f"cannot read {label} file {path!r}: {exc}") from None
    except UnicodeError as exc:
        raise InputError(f"{label} file {path!r} is not valid UTF-8: {exc}") from None
    except json.JSONDecodeError as exc:
        raise InputError(
            f"{label} file {path!r} is not valid JSON: {exc.msg} "
            f"at line {exc.lineno}, column {exc.colno}"
        ) from None


def _validate_agents(data: Any) -> None:
    if not isinstance(data, list):
        raise InputError("agents JSON must be a list")

    for index, agent in enumerate(data):
        if not isinstance(agent, dict):
            raise InputError(f"agent at index {index} must be an object")

        missing = [field for field in _AGENT_FIELDS if field not in agent]
        if missing:
            raise InputError(
                f"agent at index {index} is missing fields: {', '.join(missing)}"
            )

        if not _is_identifier(agent["id"]):
            raise InputError(f"agent at index {index} has an invalid id")
        if not _is_string_list(agent["skills"]):
            raise InputError(f"agent at index {index} has invalid skills")
        if not _is_string_list(agent["tools"]):
            raise InputError(f"agent at index {index} has invalid tools")
        if not _is_number(agent["cost_per_task"]):
            raise InputError(f"agent at index {index} has invalid cost_per_task")
        if not _is_integer(agent["latency_ms"]):
            raise InputError(f"agent at index {index} has invalid latency_ms")
        if not _is_integer(agent["max_tasks"]):
            raise InputError(f"agent at index {index} has invalid max_tasks")
        if not isinstance(agent["online"], bool):
            raise InputError(f"agent at index {index} has invalid online value")


def _validate_tasks(data: Any) -> None:
    if not isinstance(data, list):
        raise InputError("tasks JSON must be a list")

    for index, task in enumerate(data):
        if not isinstance(task, dict):
            raise InputError(f"task at index {index} must be an object")

        missing = [field for field in _TASK_FIELDS if field not in task]
        if missing:
            raise InputError(
                f"task at index {index} is missing fields: {', '.join(missing)}"
            )

        if not _is_identifier(task["id"]):
            raise InputError(f"task at index {index} has an invalid id")
        if not _is_string_list(task["required_skills"]):
            raise InputError(f"task at index {index} has invalid required_skills")
        if not _is_string_list(task["required_tools"]):
            raise InputError(f"task at index {index} has invalid required_tools")
        if not _is_integer(task["priority"]):
            raise InputError(f"task at index {index} has invalid priority")
        if not _is_number(task["max_cost"]):
            raise InputError(f"task at index {index} has invalid max_cost")
        if not _is_integer(task["max_latency_ms"]):
            raise InputError(f"task at index {index} has invalid max_latency_ms")


def _write_json(plan: dict) -> None:
    payload = json.dumps(plan, ensure_ascii=False) + "\n"
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(payload.encode("utf-8"))
        buffer.flush()
    else:
        sys.stdout.write(payload)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agent_router.cli",
        description="Route offline tasks to AI agents.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan", help="create a dispatch plan")
    plan_parser.add_argument("--agents", required=True, help="path to agents JSON")
    plan_parser.add_argument("--tasks", required=True, help="path to tasks JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        agents_data = _load_json(args.agents, "agents")
        tasks_data = _load_json(args.tasks, "tasks")
        _validate_agents(agents_data)
        _validate_tasks(tasks_data)
        plan = route_tasks(agents_data, tasks_data)
    except InputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (KeyError, TypeError, ValueError) as exc:
        print(f"error: invalid input: {exc}", file=sys.stderr)
        return 2

    _write_json(plan)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
