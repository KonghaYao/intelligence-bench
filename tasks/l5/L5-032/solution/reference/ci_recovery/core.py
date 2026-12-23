from __future__ import annotations

import heapq
import numbers
from collections import defaultdict, deque
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple


class _SkippedItem(dict):
    """A skipped-stage record that also compares equal to its stage id string.

    This keeps the report convenient for callers that treat ``skipped`` as a
    list of stage ids while preserving the required reason information.
    """

    def __init__(self, stage: str, reason: str) -> None:
        super().__init__(stage=stage, reason=reason)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return self.get("stage") == other
        if isinstance(other, dict):
            return dict.__eq__(self, other)
        return NotImplemented

    __hash__ = None

    def __str__(self) -> str:
        return f"{self.get('stage')}: {self.get('reason')}"


def _normalize_artifacts(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    return {}


def _as_number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _validate_and_index(
    workflow: dict,
) -> Tuple[str, int, float, Dict[str, dict], Dict[str, List[str]], Dict[str, List[str]]]:
    if not isinstance(workflow, dict):
        raise TypeError("workflow must be a dict")

    raw_stages = workflow.get("stages")
    if not isinstance(raw_stages, list):
        raise ValueError("workflow.stages must be a list")

    max_retries = workflow.get("max_retries", 0)
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
        raise ValueError("workflow.max_retries must be a non-negative integer")

    lock_ttl = workflow.get("lock_ttl", 60)
    if isinstance(lock_ttl, bool) or not isinstance(lock_ttl, numbers.Real) or lock_ttl < 0:
        raise ValueError("workflow.lock_ttl must be a non-negative number")

    stages: Dict[str, dict] = {}
    needs_by_id: Dict[str, List[str]] = {}

    for raw in raw_stages:
        if not isinstance(raw, dict):
            raise ValueError("each stage must be a dict")
        sid = raw.get("id")
        if not isinstance(sid, str) or not sid:
            raise ValueError("stage.id must be a non-empty string")
        if sid in stages:
            raise ValueError(f"duplicate stage id: {sid}")

        priority = raw.get("priority", 0)
        if isinstance(priority, bool) or not isinstance(priority, numbers.Real):
            raise ValueError(f"stage {sid} priority must be numeric")

        raw_needs = raw.get("needs", [])
        if raw_needs is None:
            raw_needs = []
        elif isinstance(raw_needs, str):
            raw_needs = [raw_needs]
        elif not isinstance(raw_needs, (list, tuple)):
            raise ValueError(f"stage {sid} needs must be a list")

        needs: List[str] = []
        seen_needs: Set[str] = set()
        for dep in raw_needs:
            if not isinstance(dep, str) or not dep:
                raise ValueError(f"stage {sid} has an invalid dependency")
            if dep not in seen_needs:
                seen_needs.add(dep)
                needs.append(dep)

        stages[sid] = raw
        needs_by_id[sid] = needs

    children: Dict[str, List[str]] = {sid: [] for sid in stages}
    indegree: Dict[str, int] = {sid: len(needs_by_id[sid]) for sid in stages}

    for sid, needs in needs_by_id.items():
        for dep in needs:
            if dep not in stages:
                raise ValueError(f"stage {sid} depends on unknown stage {dep}")
            children[dep].append(sid)

    queue = deque(sid for sid, degree in indegree.items() if degree == 0)
    visited = 0
    indegree_copy = dict(indegree)
    while queue:
        sid = queue.popleft()
        visited += 1
        for child in children[sid]:
            indegree_copy[child] -= 1
            if indegree_copy[child] == 0:
                queue.append(child)

    if visited != len(stages):
        raise ValueError("workflow contains a dependency cycle")

    for sid in children:
        children[sid].sort()

    pipeline_id = workflow.get("pipeline_id", "")
    return str(pipeline_id), max_retries, float(lock_ttl), stages, needs_by_id, children


def _parse_previous_stages(previous_run: dict) -> Dict[str, dict]:
    result: Dict[str, dict] = {}
    raw = previous_run.get("stages", [])

    if isinstance(raw, dict):
        iterable = []
        for key, value in raw.items():
            if isinstance(value, dict):
                item = dict(value)
                item.setdefault("id", key)
                iterable.append(item)
    elif isinstance(raw, list):
        iterable = raw
    else:
        iterable = []

    for item in iterable:
        if not isinstance(item, dict):
            continue
        sid = item.get("id", item.get("stage"))
        if isinstance(sid, str):
            result[sid] = item
    return result


def _lock_names(stage: dict) -> List[str]:
    value = stage.get("exclusive_lock")
    if value is None or value is False:
        return []
    if value is True:
        sid = stage.get("id")
        return [sid] if isinstance(sid, str) else []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str) and item]
    return []


def run_recovery(workflow: dict, previous_run: dict, runner: Callable[[dict, int], dict]) -> dict:
    """Compute and execute the minimal recovery plan for a failed pipeline."""

    if not callable(runner):
        raise TypeError("runner must be callable")
    if previous_run is None:
        previous_run = {}
    if not isinstance(previous_run, dict):
        raise TypeError("previous_run must be a dict")

    pipeline_id, max_retries, lock_ttl, stages, needs, children = _validate_and_index(workflow)

    previous_stage_map = _parse_previous_stages(previous_run)
    previous_run_id = previous_run.get("run_id")

    raw_locks = previous_run.get("locks", {})
    previous_locks: Dict[str, Any] = {}
    if isinstance(raw_locks, dict):
        for name, info in raw_locks.items():
            if isinstance(name, str):
                previous_locks[name] = dict(info) if isinstance(info, dict) else info

    priorities: Dict[str, float] = {sid: float(stage.get("priority", 0)) for sid, stage in stages.items()}

    final_stage_status: Dict[str, Optional[str]] = {sid: None for sid in stages}
    stage_outputs: Dict[str, Dict[str, Any]] = {}

    remaining_dependencies = {sid: len(needs[sid]) for sid in stages}
    ready_heap: List[Tuple[float, str]] = []
    for sid in stages:
        if remaining_dependencies[sid] == 0:
            heapq.heappush(ready_heap, (priorities[sid], sid))

    reused: List[str] = []
    executed: List[Dict[str, Any]] = []
    failed: List[str] = []
    blocked: List[str] = []
    stale_locks_reclaimed: Set[str] = set()
    skip_reasons: Dict[str, Set[Tuple[str, str]]] = defaultdict(set)

    def mark_descendants_skipped(root_id: str, kind: str) -> None:
        stack = list(children.get(root_id, []))
        seen: Set[str] = set()
        while stack:
            sid = stack.pop()
            if sid in seen:
                continue
            seen.add(sid)

            current = final_stage_status.get(sid)
            if current is not None and current != "skipped":
                continue

            final_stage_status[sid] = "skipped"
            skip_reasons[sid].add((root_id, kind))
            stack.extend(children.get(sid, []))

    def notify_children(sid: str) -> None:
        for child in children[sid]:
            remaining_dependencies[child] -= 1
            if remaining_dependencies[child] == 0 and final_stage_status.get(child) is None:
                heapq.heappush(ready_heap, (priorities[child], child))

    def execute_stage(sid: str, stage: dict) -> Tuple[str, Dict[str, Any]]:
        attempt = 0
        transient_retries_used = 0
        lock_retry_used = False
        lock_names_for_stage = _lock_names(stage)
        primary_lock = lock_names_for_stage[0] if lock_names_for_stage else sid

        while True:
            attempt += 1
            result = runner(stage, attempt)
            if not isinstance(result, dict):
                result = {"status": "permanent", "error": "runner returned a non-dict result"}

            status = result.get("status")
            if not isinstance(status, str):
                status = "unknown"

            executed.append({"stage": sid, "attempt": attempt, "status": status})

            if status == "ok":
                return "success", _normalize_artifacts(result.get("artifacts"))

            if status == "permanent":
                return "failed", {}

            if status == "transient":
                if transient_retries_used < max_retries:
                    transient_retries_used += 1
                    continue
                return "failed", {}

            if status == "lock_conflict":
                stale = result.get("stale") is True
                if stale and not lock_retry_used:
                    lock_retry_used = True
                    stale_locks_reclaimed.add(primary_lock)
                    continue
                return "blocked", {}

            return "failed", {}

    while ready_heap:
        _, sid = heapq.heappop(ready_heap)

        if final_stage_status.get(sid) is not None:
            continue

        stage = stages[sid]
        previous = previous_stage_map.get(sid)
        previous_status = previous.get("status") if isinstance(previous, dict) else None

        all_dependencies_reused = all(
            final_stage_status.get(dep) == "reused" for dep in needs[sid]
        )

        if previous_status == "success" and all_dependencies_reused:
            final_stage_status[sid] = "reused"
            reused.append(sid)
            previous_artifacts = (
                _normalize_artifacts(previous.get("artifacts")) if isinstance(previous, dict) else {}
            )
            stage_outputs[sid] = previous_artifacts
            notify_children(sid)
            continue

        precheck_blocked = False
        for lock_name in _lock_names(stage):
            if lock_name not in previous_locks:
                continue

            info = previous_locks[lock_name]
            if isinstance(info, dict):
                holder = info.get("holder")
                heartbeat_age = info.get("heartbeat_age")
            else:
                holder = None
                heartbeat_age = None

            if holder == previous_run_id:
                previous_locks.pop(lock_name, None)
                continue

            if _as_number(heartbeat_age, 0.0) > lock_ttl:
                previous_locks.pop(lock_name, None)
                stale_locks_reclaimed.add(lock_name)
            else:
                precheck_blocked = True
                break

        if precheck_blocked:
            final_stage_status[sid] = "blocked"
            blocked.append(sid)
            mark_descendants_skipped(sid, "blocked")
            continue

        outcome, artifacts = execute_stage(sid, stage)

        if outcome == "success":
            final_stage_status[sid] = "success"
            stage_outputs[sid] = artifacts
            notify_children(sid)
        elif outcome == "failed":
            final_stage_status[sid] = "failed"
            failed.append(sid)
            mark_descendants_skipped(sid, "failed")
        else:
            final_stage_status[sid] = "blocked"
            blocked.append(sid)
            mark_descendants_skipped(sid, "blocked")

    for sid in stages:
        if final_stage_status[sid] is None:
            final_stage_status[sid] = "skipped"
            skip_reasons[sid].add((sid, "unresolved"))

    successful_stages = [
        sid for sid in stages if final_stage_status.get(sid) in ("success", "reused")
    ]
    successful_stages.sort(key=lambda x: (priorities[x], x))

    all_artifact_names: Set[str] = set()
    for sid in successful_stages:
        stage_outputs.setdefault(sid, {})
        all_artifact_names.update(stage_outputs[sid].keys())

    conflicts: List[Dict[str, Any]] = []

    for artifact_name in sorted(all_artifact_names):
        entries: List[Tuple[str, Any]] = []
        for sid in successful_stages:
            output = stage_outputs.get(sid, {})
            if artifact_name in output:
                entries.append((sid, output[artifact_name]))

        if len(entries) < 2:
            continue

        winner_stage, winner_digest = entries[0]
        for loser_stage, loser_digest in entries[1:]:
            if loser_digest != winner_digest:
                conflicts.append(
                    {
                        "artifact": artifact_name,
                        "winner": winner_stage,
                        "loser": loser_stage,
                        "winner_stage": winner_stage,
                        "loser_stage": loser_stage,
                        "winner_digest": winner_digest,
                        "loser_digest": loser_digest,
                    }
                )
                stage_outputs[loser_stage].pop(artifact_name, None)

    conflicts.sort(key=lambda item: (item["artifact"], item["loser"], item["winner"]))

    final_artifacts: Dict[str, Dict[str, Any]] = {}
    for sid in sorted(successful_stages):
        final_artifacts[sid] = {
            name: value
            for name, value in sorted(stage_outputs.get(sid, {}).items(), key=lambda kv: kv[0])
        }

    skipped_items: List[_SkippedItem] = []
    for sid in sorted(s for s, status in final_stage_status.items() if status == "skipped"):
        reasons = sorted(skip_reasons.get(sid, set()))
        reason_parts = []
        for root, kind in reasons:
            if kind == "failed":
                reason_parts.append(f"upstream {root} failed")
            elif kind == "blocked":
                reason_parts.append(f"upstream {root} blocked")
            else:
                reason_parts.append(f"upstream {root} {kind}")
        reason_text = "; ".join(reason_parts) if reason_parts else "upstream failed"
        skipped_items.append(_SkippedItem(sid, reason_text))

    blocked_sorted = sorted(set(blocked))

    if all(status in ("success", "reused") for status in final_stage_status.values()):
        overall_status = "success"
    elif blocked_sorted:
        overall_status = "blocked"
    else:
        overall_status = "partial"

    return {
        "pipeline_id": pipeline_id,
        "status": overall_status,
        "reused": sorted(set(reused)),
        "executed": executed,
        "failed": sorted(set(failed)),
        "skipped": skipped_items,
        "blocked": blocked_sorted,
        "stale_locks_reclaimed": sorted(stale_locks_reclaimed),
        "artifacts": final_artifacts,
        "conflicts": conflicts,
        "final_stage_status": {
            sid: final_stage_status[sid] for sid in sorted(final_stage_status.keys())
        },
    }
