from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from typing import Any

__all__ = ["plan_release"]


def _is_sequence(value: Any) -> bool:
    return isinstance(value, (list, tuple))


def _string_value(value: Any, name: str) -> str:
    if not isinstance(value, str) or value == "":
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _string_sequence(value: Any, name: str) -> list[str]:
    if not _is_sequence(value):
        raise ValueError(f"{name} must be a list of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or item == "":
            raise ValueError(f"{name} must contain non-empty strings")
        result.append(item)
    return result


def _integer_value(value: Any, name: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _normalize_repos(repos: Any) -> dict[str, dict[str, Any]]:
    if not _is_sequence(repos):
        raise ValueError("repos must be a list")
    result: dict[str, dict[str, Any]] = {}
    for item in repos:
        if not isinstance(item, Mapping):
            raise ValueError("each repo must be an object")
        if "repo" not in item or "allowed_tools" not in item:
            raise ValueError("repo entries require repo and allowed_tools")
        repo_id = _string_value(item["repo"], "repo")
        if repo_id in result:
            raise ValueError(f"duplicate repo: {repo_id}")
        tools = _string_sequence(item["allowed_tools"], "allowed_tools")
        result[repo_id] = {"repo": repo_id, "allowed_tools": frozenset(tools)}
    return result


def _normalize_runners(runners: Any) -> list[dict[str, Any]]:
    if not _is_sequence(runners):
        raise ValueError("runners must be a list")
    required = (
        "id",
        "tools",
        "environments",
        "regions",
        "secret_scopes",
        "max_parallel",
        "cost_cents_per_min",
        "online",
    )
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in runners:
        if not isinstance(item, Mapping):
            raise ValueError("each runner must be an object")
        if any(key not in item for key in required):
            raise ValueError("runner entry is missing required fields")
        runner_id = _string_value(item["id"], "runner.id")
        if runner_id in seen:
            raise ValueError(f"duplicate runner id: {runner_id}")
        seen.add(runner_id)
        if not isinstance(item["online"], bool):
            raise ValueError("runner.online must be a boolean")
        result.append(
            {
                "id": runner_id,
                "tools": frozenset(_string_sequence(item["tools"], "runner.tools")),
                "environments": frozenset(
                    _string_sequence(item["environments"], "runner.environments")
                ),
                "regions": frozenset(_string_sequence(item["regions"], "runner.regions")),
                "secret_scopes": frozenset(
                    _string_sequence(item["secret_scopes"], "runner.secret_scopes")
                ),
                "max_parallel": _integer_value(
                    item["max_parallel"], "runner.max_parallel", minimum=1
                ),
                "cost_cents_per_min": _integer_value(
                    item["cost_cents_per_min"],
                    "runner.cost_cents_per_min",
                    minimum=0,
                ),
                "online": item["online"],
            }
        )
    return result


def _normalize_approvers(approvers: Any) -> list[dict[str, Any]]:
    if not _is_sequence(approvers):
        raise ValueError("approvers must be a list")
    required = (
        "id",
        "scopes",
        "can_approve",
        "on_call",
        "max_pending",
        "current_pending",
    )
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in approvers:
        if not isinstance(item, Mapping):
            raise ValueError("each approver must be an object")
        if any(key not in item for key in required):
            raise ValueError("approver entry is missing required fields")
        approver_id = _string_value(item["id"], "approver.id")
        if approver_id in seen:
            raise ValueError(f"duplicate approver id: {approver_id}")
        seen.add(approver_id)
        if not isinstance(item["on_call"], bool):
            raise ValueError("approver.on_call must be a boolean")
        result.append(
            {
                "id": approver_id,
                "scopes": frozenset(_string_sequence(item["scopes"], "approver.scopes")),
                "can_approve": frozenset(
                    _string_sequence(item["can_approve"], "approver.can_approve")
                ),
                "on_call": item["on_call"],
                "max_pending": _integer_value(
                    item["max_pending"], "approver.max_pending", minimum=0
                ),
                "current_pending": _integer_value(
                    item["current_pending"], "approver.current_pending", minimum=0
                ),
            }
        )
    return result


def _blocked(
    release: Mapping[str, Any],
    reason: str,
    approval_required: bool | None = None,
) -> dict[str, Any]:
    if approval_required is None:
        raw_required = release.get("requires_approval", False)
        approval_required = raw_required if isinstance(raw_required, bool) else False
    raw_release_id = release.get("release_id")
    release_id = raw_release_id if isinstance(raw_release_id, str) else None
    return {
        "release_id": release_id,
        "status": "blocked",
        "reason": reason,
        "approval": {"required": approval_required, "approver_id": None},
        "steps": [],
        "rollback": [],
        "unscheduled": [],
        "total_cost_cents": 0,
    }


def _runner_base_eligible(
    runner: Mapping[str, Any], environment: str, region: str, repo_id: str
) -> bool:
    return (
        runner["online"] is True
        and environment in runner["environments"]
        and (region in runner["regions"] or "global" in runner["regions"])
        and repo_id in runner["secret_scopes"]
    )


def _runner_slot_ok(
    intervals: list[tuple[int, int]],
    start: int,
    end: int,
    max_parallel: int,
) -> bool:
    if not intervals:
        return True

    sample_points = [start]
    for interval_start, _interval_end in intervals:
        if start <= interval_start < end:
            sample_points.append(interval_start)

    for point in sample_points:
        count = 0
        for interval_start, interval_end in intervals:
            if interval_start <= point < interval_end:
                count += 1
                if count >= max_parallel:
                    return False
    return True


def _earliest_start(
    ready: int,
    duration: int,
    runner_intervals: list[tuple[int, int]],
    lock_intervals: list[tuple[int, int]],
    max_parallel: int,
) -> int:
    candidates: set[int] = {ready}
    for _start, end in runner_intervals:
        if end > ready:
            candidates.add(end)
    for _start, end in lock_intervals:
        if end > ready:
            candidates.add(end)

    for start in sorted(candidates):
        end = start + duration

        lock_conflict = False
        for lock_start, lock_end in lock_intervals:
            if start < lock_end and lock_start < end:
                lock_conflict = True
                break
        if lock_conflict:
            continue

        if _runner_slot_ok(runner_intervals, start, end, max_parallel):
            return start

    # The maximum existing interval end is always a feasible candidate.
    return max(candidates)


def _has_dependency_cycle(steps: list[dict[str, Any]]) -> bool:
    indegree: dict[str, int] = {}
    dependents: dict[str, list[str]] = {step["id"]: [] for step in steps}

    for step in steps:
        step_id = step["id"]
        deps = step["depends_on"]
        indegree[step_id] = len(deps)
        for dep in deps:
            dependents[dep].append(step_id)

    queue = deque(step_id for step_id, degree in indegree.items() if degree == 0)
    visited = 0
    while queue:
        current = queue.popleft()
        visited += 1
        for dependent in dependents[current]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                queue.append(dependent)

    return visited != len(steps)


def plan_release(
    repos: Any,
    runners: Any,
    release: Any,
    approvers: Any,
) -> dict[str, Any]:
    repo_map = _normalize_repos(repos)
    normalized_runners = _normalize_runners(runners)
    normalized_approvers = _normalize_approvers(approvers)

    if not isinstance(release, Mapping):
        raise ValueError("release must be an object")

    if "freeze_window" in release:
        freeze_value = release["freeze_window"]
        if not isinstance(freeze_value, bool):
            raise ValueError("release.freeze_window must be a boolean")
        if freeze_value:
            return _blocked(release, "freeze_window")

    required_release_fields = (
        "release_id",
        "environment",
        "region",
        "change_risk",
        "requires_approval",
        "freeze_window",
        "steps",
    )
    if any(field not in release for field in required_release_fields):
        return _blocked(release, "unknown_repo")

    release_id = _string_value(release["release_id"], "release.release_id")
    environment = _string_value(release["environment"], "release.environment")
    region = _string_value(release["region"], "release.region")
    change_risk = _string_value(release["change_risk"], "release.change_risk")
    if change_risk not in ("low", "medium", "high"):
        raise ValueError("release.change_risk must be low, medium, or high")

    if not isinstance(release["requires_approval"], bool):
        raise ValueError("release.requires_approval must be a boolean")
    if not isinstance(release["freeze_window"], bool):
        raise ValueError("release.freeze_window must be a boolean")

    raw_steps = release["steps"]
    if not _is_sequence(raw_steps):
        raise ValueError("release.steps must be a list")

    required_step_fields = ("id", "repo", "tool_candidates", "estimated_minutes")
    for raw_step in raw_steps:
        if not isinstance(raw_step, Mapping):
            raise ValueError("each release step must be an object")
        if any(field not in raw_step for field in required_step_fields):
            return _blocked(release, "unknown_repo")
        raw_repo = raw_step["repo"]
        if not isinstance(raw_repo, str) or raw_repo == "":
            raise ValueError("step.repo must be a non-empty string")
        if raw_repo not in repo_map:
            return _blocked(release, "unknown_repo")

    steps: list[dict[str, Any]] = []
    step_ids: set[str] = set()

    for index, raw_step in enumerate(raw_steps):
        step_id = _string_value(raw_step["id"], "step.id")
        if step_id in step_ids:
            raise ValueError(f"duplicate step id: {step_id}")
        step_ids.add(step_id)

        repo_id = _string_value(raw_step["repo"], "step.repo")
        tool_candidates = _string_sequence(
            raw_step["tool_candidates"], "step.tool_candidates"
        )

        if "rollback_tool_candidates" in raw_step:
            rollback_candidates = _string_sequence(
                raw_step["rollback_tool_candidates"],
                "step.rollback_tool_candidates",
            )
        else:
            rollback_candidates = []

        estimated_minutes = _integer_value(
            raw_step["estimated_minutes"], "step.estimated_minutes", minimum=1
        )

        raw_dependencies = raw_step.get("depends_on", [])
        dependency_list = _string_sequence(raw_dependencies, "step.depends_on")
        dependencies: list[str] = []
        seen_dependencies: set[str] = set()
        for dependency in dependency_list:
            if dependency not in seen_dependencies:
                dependencies.append(dependency)
                seen_dependencies.add(dependency)

        raw_lock = raw_step.get("needs_lock", "")
        if raw_lock is None:
            lock_name: str | None = None
        elif isinstance(raw_lock, str):
            lock_name = raw_lock if raw_lock != "" else None
        else:
            raise ValueError("step.needs_lock must be a string or null")

        steps.append(
            {
                "id": step_id,
                "repo": repo_id,
                "tool_candidates": tool_candidates,
                "rollback_tool_candidates": rollback_candidates,
                "estimated_minutes": estimated_minutes,
                "depends_on": dependencies,
                "needs_lock": lock_name,
                "index": index,
            }
        )

    for step in steps:
        for dependency in step["depends_on"]:
            if dependency not in step_ids:
                raise ValueError(f"unknown dependency: {dependency}")

    if _has_dependency_cycle(steps):
        return _blocked(release, "dependency_cycle")

    involved_repos = {step["repo"] for step in steps}
    requires_approval = release["requires_approval"]

    if requires_approval:
        eligible_approvers = []
        for approver in normalized_approvers:
            if not approver["on_call"]:
                continue
            if not involved_repos.issubset(approver["scopes"]):
                continue
            if change_risk not in approver["can_approve"]:
                continue
            if approver["current_pending"] >= approver["max_pending"]:
                continue
            eligible_approvers.append(approver)

        if not eligible_approvers:
            return _blocked(release, "no_approver", approval_required=True)

        selected_approver = min(
            eligible_approvers,
            key=lambda approver: (approver["current_pending"], approver["id"]),
        )
        approval = {"required": True, "approver_id": selected_approver["id"]}
    else:
        approval = {"required": False, "approver_id": None}

    runner_intervals: dict[str, list[tuple[int, int]]] = {
        runner["id"]: [] for runner in normalized_runners
    }
    lock_intervals: dict[str, list[tuple[int, int]]] = {}
    scheduled_by_id: dict[str, dict[str, Any]] = {}
    scheduled_records: list[dict[str, Any]] = []
    unscheduled_reasons: dict[str, str] = {}

    while True:
        progressed = False

        for step in steps:
            step_id = step["id"]
            if step_id in scheduled_by_id or step_id in unscheduled_reasons:
                continue

            dependencies = step["depends_on"]
            if any(dep in unscheduled_reasons for dep in dependencies):
                unscheduled_reasons[step_id] = "dependency_failed"
                progressed = True
                continue

            if not all(dep in scheduled_by_id for dep in dependencies):
                continue

            ready_minute = max(
                (scheduled_by_id[dep]["end_minute"] for dep in dependencies),
                default=0,
            )

            repo_allowed_tools = repo_map[step["repo"]]["allowed_tools"]
            lock_name = step["needs_lock"]
            current_lock_intervals = (
                lock_intervals.get(lock_name, []) if lock_name is not None else []
            )

            best_choice: dict[str, Any] | None = None
            best_key: tuple[int, int, int, str] | None = None

            for runner in normalized_runners:
                if not _runner_base_eligible(
                    runner, environment, region, step["repo"]
                ):
                    continue

                selected_tool: str | None = None
                selected_tool_index = -1
                for candidate_index, candidate_tool in enumerate(
                    step["tool_candidates"]
                ):
                    if (
                        candidate_tool in repo_allowed_tools
                        and candidate_tool in runner["tools"]
                    ):
                        selected_tool = candidate_tool
                        selected_tool_index = candidate_index
                        break

                if selected_tool is None:
                    continue

                runner_id = runner["id"]
                start_minute = _earliest_start(
                    ready_minute,
                    step["estimated_minutes"],
                    runner_intervals[runner_id],
                    current_lock_intervals,
                    runner["max_parallel"],
                )
                end_minute = start_minute + step["estimated_minutes"]
                cost_cents = (
                    step["estimated_minutes"] * runner["cost_cents_per_min"]
                )

                choice_key = (
                    end_minute,
                    selected_tool_index,
                    runner["cost_cents_per_min"],
                    runner_id,
                )

                if best_choice is None or best_key is None or choice_key < best_key:
                    best_key = choice_key
                    best_choice = {
                        "runner_id": runner_id,
                        "tool": selected_tool,
                        "start_minute": start_minute,
                        "end_minute": end_minute,
                        "cost_cents": cost_cents,
                    }

            if best_choice is None:
                unscheduled_reasons[step_id] = "no_eligible_runner"
                progressed = True
                continue

            lock_value = step["needs_lock"]
            record = {
                "step_id": step_id,
                "runner_id": best_choice["runner_id"],
                "tool": best_choice["tool"],
                "start_minute": best_choice["start_minute"],
                "end_minute": best_choice["end_minute"],
                "cost_cents": best_choice["cost_cents"],
                "lock": lock_value,
                "_index": step["index"],
            }

            scheduled_by_id[step_id] = record
            scheduled_records.append(record)
            runner_intervals[record["runner_id"]].append(
                (record["start_minute"], record["end_minute"])
            )
            if lock_value is not None:
                lock_intervals.setdefault(lock_value, []).append(
                    (record["start_minute"], record["end_minute"])
                )
            progressed = True

        if not progressed:
            break

    # With cycles and unknown dependencies already rejected, this is defensive only.
    for step in steps:
        if (
            step["id"] not in scheduled_by_id
            and step["id"] not in unscheduled_reasons
        ):
            unscheduled_reasons[step["id"]] = "dependency_failed"

    output_steps = [
        {
            "step_id": record["step_id"],
            "runner_id": record["runner_id"],
            "tool": record["tool"],
            "start_minute": record["start_minute"],
            "end_minute": record["end_minute"],
            "cost_cents": record["cost_cents"],
            "lock": record["lock"],
        }
        for record in sorted(
            scheduled_records,
            key=lambda item: (item["start_minute"], item["_index"]),
        )
    ]

    rollback_records: list[dict[str, Any]] = []
    rollback_source = sorted(
        scheduled_records,
        key=lambda item: (
            item["end_minute"],
            item["start_minute"],
            item["_index"],
        ),
        reverse=True,
    )
    step_by_id = {step["id"]: step for step in steps}

    for scheduled in rollback_source:
        step = step_by_id[scheduled["step_id"]]
        repo_id = step["repo"]
        repo_allowed_tools = repo_map[repo_id]["allowed_tools"]

        chosen_tool: str | None = None
        chosen_runner: dict[str, Any] | None = None

        for rollback_tool in step["rollback_tool_candidates"]:
            if rollback_tool not in repo_allowed_tools:
                continue

            legal_runners = [
                runner
                for runner in normalized_runners
                if _runner_base_eligible(runner, environment, region, repo_id)
                and rollback_tool in runner["tools"]
            ]
            if not legal_runners:
                continue

            chosen_runner = min(
                legal_runners,
                key=lambda runner: (runner["cost_cents_per_min"], runner["id"]),
            )
            chosen_tool = rollback_tool
            break

        if chosen_tool is None or chosen_runner is None:
            rollback_records.append(
                {
                    "step_id": scheduled["step_id"],
                    "tool": None,
                    "runner_id": None,
                    "status": "unavailable",
                    "reason": "no_eligible_runner",
                }
            )
        else:
            rollback_records.append(
                {
                    "step_id": scheduled["step_id"],
                    "tool": chosen_tool,
                    "runner_id": chosen_runner["id"],
                    "status": "ready",
                    "reason": None,
                }
            )

    unscheduled_output = [
        {"step_id": step["id"], "reason": unscheduled_reasons[step["id"]]}
        for step in steps
        if step["id"] in unscheduled_reasons
    ]

    total_cost_cents = sum(record["cost_cents"] for record in scheduled_records)
    status = "partial" if unscheduled_output else "ready"

    return {
        "release_id": release_id,
        "status": status,
        "reason": None,
        "approval": approval,
        "steps": output_steps,
        "rollback": rollback_records,
        "unscheduled": unscheduled_output,
        "total_cost_cents": total_cost_cents,
    }
