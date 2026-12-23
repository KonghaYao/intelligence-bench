from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


class ValidationError(ValueError):
    """Raised when a scenario does not satisfy the input schema."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_scenario(scenario: Any) -> tuple[int, list[tuple[str, int, int, list[str]]]]:
    if not isinstance(scenario, dict):
        raise ValidationError("scenario must be a JSON object")

    max_rounds = scenario.get("max_rounds", 100)
    if not _is_int(max_rounds) or max_rounds < 1:
        raise ValidationError("max_rounds must be an integer >= 1")

    raw_tasks = scenario.get("tasks")
    if not isinstance(raw_tasks, list) or len(raw_tasks) == 0:
        raise ValidationError("tasks must be a non-empty list")

    seen_ids: set[str] = set()
    specs: list[tuple[str, int, int, list[str]]] = []

    for index, raw in enumerate(raw_tasks):
        if not isinstance(raw, dict):
            raise ValidationError(f"task at index {index} must be an object")

        task_id = raw.get("task_id")
        if not isinstance(task_id, str) or task_id == "":
            raise ValidationError(f"task at index {index} has an empty or invalid task_id")
        if task_id in seen_ids:
            raise ValidationError(f"duplicate task_id: {task_id}")
        seen_ids.add(task_id)

        priority = raw.get("priority")
        if not _is_int(priority):
            raise ValidationError(f"task {task_id!r} has a non-integer priority")

        max_retries = raw.get("max_retries")
        if not _is_int(max_retries) or max_retries < 0:
            raise ValidationError(
                f"task {task_id!r} max_retries must be an integer >= 0"
            )

        locks = raw.get("locks")
        if not isinstance(locks, list) or len(locks) == 0:
            raise ValidationError(f"task {task_id!r} locks must be a non-empty list")

        normalized_locks: list[str] = []
        for lock in locks:
            if not isinstance(lock, str) or lock == "":
                raise ValidationError(
                    f"task {task_id!r} contains an empty or invalid lock name"
                )
            normalized_locks.append(lock)

        specs.append((task_id, priority, max_retries, normalized_locks))

    return max_rounds, specs


@dataclass
class TaskState:
    task_id: str
    priority: int
    max_retries: int
    locks: list[str]
    status: str = "active"
    attempts: int = 1
    retries: int = 0
    next_index: int = 0
    held: set[str] = field(default_factory=set)
    restart_pending: bool = False
    completed_round: Optional[int] = None
    failed_reason: Optional[str] = None


def _release_all(task: TaskState, holders: dict[str, str]) -> None:
    for resource in list(task.held):
        if holders.get(resource) == task.task_id:
            del holders[resource]
    task.held.clear()


def _find_cycle(
    active_ids: set[str], graph: dict[str, str]
) -> Optional[list[str]]:
    """Find the first cycle using DFS over task ids in ascending order."""
    state: dict[str, int] = {task_id: 0 for task_id in active_ids}

    for start in sorted(active_ids):
        if state.get(start, 0) != 0:
            continue

        path: list[str] = []
        position: dict[str, int] = {}
        current: Optional[str] = start

        while current is not None and current in active_ids:
            current_state = state.get(current, 0)

            if current_state == 2:
                break

            if current_state == 1:
                cycle_start = position.get(current)
                if cycle_start is not None:
                    return path[cycle_start:]
                break

            state[current] = 1
            position[current] = len(path)
            path.append(current)
            current = graph.get(current)

        for node in path:
            state[node] = 2

    return None


def _all_terminal(tasks: list[TaskState]) -> bool:
    return all(task.status in ("completed", "failed") for task in tasks)


def run_scenario(scenario: Any) -> dict[str, Any]:
    """Execute a validated scenario and return the report dictionary."""
    max_rounds, specs = _validate_scenario(scenario)

    tasks: list[TaskState] = [
        TaskState(
            task_id=task_id,
            priority=priority,
            max_retries=max_retries,
            locks=list(locks),
        )
        for task_id, priority, max_retries, locks in specs
    ]
    tasks_by_id: dict[str, TaskState] = {task.task_id: task for task in tasks}

    holders: dict[str, str] = {}
    deadlocks: list[dict[str, Any]] = []
    rounds = 0

    for round_number in range(1, max_rounds + 1):
        if _all_terminal(tasks):
            break

        rounds = round_number

        # Tasks sacrificed in the preceding round begin a fresh attempt now.
        for task in tasks:
            if task.status == "active" and task.restart_pending:
                task.restart_pending = False
                task.next_index = 0

        waiting: dict[str, str] = {}

        # Step 1: each eligible active task requests exactly one next lock.
        eligible = [
            task
            for task in tasks
            if task.status == "active" and not task.restart_pending
        ]
        eligible.sort(key=lambda task: (task.priority, task.task_id))

        for task in eligible:
            resource = task.locks[task.next_index]
            holder_id = holders.get(resource)

            if holder_id is None:
                holders[resource] = task.task_id
                task.held.add(resource)
                task.next_index += 1
            elif holder_id == task.task_id:
                # Re-entrant acquisition by the current holder passes directly.
                task.held.add(resource)
                task.next_index += 1
            else:
                waiting[task.task_id] = holder_id

        # Step 2: tasks holding every required lock complete and release them.
        completed_this_round = [
            task
            for task in tasks
            if task.status == "active" and task.next_index >= len(task.locks)
        ]
        completed_this_round.sort(key=lambda task: task.task_id)

        for task in completed_this_round:
            if task.status != "active":
                continue
            task.status = "completed"
            task.completed_round = round_number
            task.restart_pending = False
            waiting.pop(task.task_id, None)
            for applicant, target in list(waiting.items()):
                if target == task.task_id:
                    del waiting[applicant]
            _release_all(task, holders)

        # Step 3: repeatedly detect and resolve cycles in the wait-for graph.
        while True:
            active_ids = {
                task.task_id for task in tasks if task.status == "active"
            }

            graph: dict[str, str] = {}
            for task_id in sorted(active_ids):
                target = waiting.get(task_id)
                if target is not None and target in active_ids:
                    graph[task_id] = target

            cycle = _find_cycle(active_ids, graph)
            if cycle is None:
                break

            victim_id = max(
                cycle,
                key=lambda task_id: (
                    tasks_by_id[task_id].priority,
                    tasks_by_id[task_id].task_id,
                ),
            )
            victim = tasks_by_id[victim_id]

            # Releasing the victim's locks invalidates wait edges held on it.
            _release_all(victim, holders)
            waiting.pop(victim_id, None)
            for applicant, target in list(waiting.items()):
                if target == victim_id:
                    del waiting[applicant]

            if victim.retries < victim.max_retries:
                victim.attempts += 1
                victim.retries += 1
                victim.next_index = 0
                victim.restart_pending = True
                action = "retry"
            else:
                victim.status = "failed"
                victim.failed_reason = "deadlock_retry_exhausted"
                victim.restart_pending = False
                action = "failed"

            deadlocks.append(
                {
                    "round": round_number,
                    "cycle": list(cycle),
                    "victim": victim_id,
                    "action": action,
                }
            )

            if _all_terminal(tasks):
                break

        if _all_terminal(tasks):
            break

    # Any task still active after the round budget becomes pending.
    for task in tasks:
        if task.status == "active":
            task.status = "pending"
            task.restart_pending = False

    ordered_tasks = sorted(tasks, key=lambda task: task.task_id)
    task_reports = [
        {
            "task_id": task.task_id,
            "status": task.status,
            "attempts": task.attempts,
            "retries": task.retries,
            "completed_round": task.completed_round,
            "failed_reason": task.failed_reason,
        }
        for task in ordered_tasks
    ]

    completed_count = sum(1 for task in tasks if task.status == "completed")
    failed_count = sum(1 for task in tasks if task.status == "failed")
    pending_count = sum(1 for task in tasks if task.status == "pending")

    if pending_count > 0:
        overall_status = "timeout"
    elif completed_count == len(tasks):
        overall_status = "completed"
    elif failed_count == len(tasks):
        overall_status = "failed"
    else:
        overall_status = "partial"

    metrics = {
        "deadlocks_detected": len(deadlocks),
        "aborts": sum(1 for event in deadlocks if event["action"] == "failed"),
        "retries": sum(task.retries for task in tasks),
        "completed": completed_count,
        "failed": failed_count,
        "pending": pending_count,
    }

    return {
        "status": overall_status,
        "rounds": rounds,
        "tasks": task_reports,
        "deadlocks": deadlocks,
        "metrics": metrics,
    }
