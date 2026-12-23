import sys
from collections import deque

from .common import DependencyCycleError, InfeasibleError


def ensure_acyclic(request):
    changes = request["changes"]
    ids = [change["id"] for change in changes]
    id_set = set(ids)
    adjacency = {change_id: set() for change_id in ids}
    indegree = {change_id: 0 for change_id in ids}

    def add_edge(source, target):
        if source not in id_set or target not in id_set:
            return
        if target not in adjacency[source]:
            adjacency[source].add(target)
            indegree[target] += 1

    for change in changes:
        change_id = change["id"]
        for dep in change["requires"]:
            add_edge(dep, change_id)
        replacement = change["replacement"]
        if replacement is not None:
            add_edge(replacement, change_id)

    queue = deque(sorted(change_id for change_id in ids if indegree[change_id] == 0))
    processed = 0

    while queue:
        current = queue.popleft()
        processed += 1
        for target in sorted(adjacency[current]):
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)

    if processed != len(ids):
        raise DependencyCycleError("requires/replacement dependency graph contains a cycle")


def _schedule_changes(request):
    current_version = request["current_version"]
    target_version = request["target_version"]
    release_capacity = request["release_capacity"]
    changes = {change["id"]: change for change in request["changes"]}
    ids = sorted(changes)

    base_lo = {}
    base_hi = {}

    for change_id in ids:
        change = changes[change_id]
        low = max(change["window"][0], current_version + 1)
        if change["breaking"]:
            low = max(low, current_version + 2)
        high = min(change["window"][1], target_version)
        if low > high:
            raise InfeasibleError(
                f"change {change_id!r} has no feasible version within its window"
            )
        base_lo[change_id] = low
        base_hi[change_id] = high

    predecessor_lags = {change_id: {} for change_id in ids}
    for change_id in ids:
        change = changes[change_id]
        for dep in change["requires"]:
            previous = predecessor_lags[change_id].get(dep, 0)
            predecessor_lags[change_id][dep] = max(previous, 1)
        if change["breaking"]:
            replacement = change["replacement"]
            previous = predecessor_lags[change_id].get(replacement, 0)
            predecessor_lags[change_id][replacement] = max(previous, 2)

    predecessor_lags = {
        change_id: sorted(mapping.items(), key=lambda pair: pair[0])
        for change_id, mapping in predecessor_lags.items()
    }

    successor_lags = {change_id: [] for change_id in ids}
    for change_id in ids:
        for pred, lag in predecessor_lags[change_id]:
            successor_lags[pred].append((change_id, lag))
    for change_id in ids:
        successor_lags[change_id].sort(key=lambda pair: pair[0])

    used_capacity = {
        version: 0
        for version in range(current_version + 1, target_version + 1)
    }
    assignment = {}

    sys.setrecursionlimit(max(sys.getrecursionlimit(), len(ids) * 10 + 100))

    def compute_best_candidate():
        best_key = None
        best_id = None
        best_versions = None

        for change_id in ids:
            if change_id in assignment:
                continue

            low = base_lo[change_id]
            high = base_hi[change_id]

            for pred, lag in predecessor_lags[change_id]:
                if pred in assignment:
                    low = max(low, assignment[pred] + lag)
                else:
                    low = max(low, base_lo[pred] + lag)

            for succ, lag in successor_lags[change_id]:
                if succ in assignment:
                    high = min(high, assignment[succ] - lag)
                else:
                    high = min(high, base_hi[succ] - lag)

            if low > high:
                return None, None, None

            cost = changes[change_id]["cost"]
            candidates = []
            for version in range(low, high + 1):
                if version not in used_capacity:
                    continue
                if used_capacity[version] + cost <= release_capacity:
                    candidates.append(version)

            if not candidates:
                return None, None, None

            key = (len(candidates), high, change_id)
            if best_key is None or key < best_key:
                best_key = key
                best_id = change_id
                best_versions = candidates

        return best_id, best_versions, True

    def search():
        if len(assignment) == len(ids):
            return dict(assignment)

        change_id, candidates, ok = compute_best_candidate()
        if change_id is None or not ok:
            return None

        cost = changes[change_id]["cost"]
        for version in candidates:
            assignment[change_id] = version
            used_capacity[version] += cost
            result = search()
            if result is not None:
                return result
            used_capacity[version] -= cost
            del assignment[change_id]

        return None

    result = search()
    if result is None:
        raise InfeasibleError("no schedule satisfies windows, dependencies, capacity, and intervals")
    return result


def build_plan(request):
    ensure_acyclic(request)
    assignments = _schedule_changes(request)

    current_version = request["current_version"]
    target_version = request["target_version"]
    changes = request["changes"]

    items_by_version = {
        version: []
        for version in range(current_version + 1, target_version + 1)
    }

    for change in changes:
        change_id = change["id"]
        version = assignments[change_id]
        items_by_version[version].append(
            {
                "id": change_id,
                "kind": change["kind"],
                "cost": change["cost"],
                "depends_on": sorted(change["requires"]),
            }
        )

        if change["breaking"]:
            bridge_version = version - 1
            items_by_version[bridge_version].append(
                {
                    "id": f"bridge:{change_id}",
                    "kind": "bridge",
                    "cost": 0,
                    "depends_on": [change["replacement"]],
                }
            )

    releases = []
    for version in range(current_version + 1, target_version + 1):
        items = sorted(items_by_version[version], key=lambda item: item["id"])
        used_capacity = sum(
            item["cost"] for item in items if item["kind"] != "bridge"
        )
        releases.append(
            {
                "version": version,
                "items": items,
                "used_capacity": used_capacity,
                "rollback_checkpoint": f"cp-v{version}",
            }
        )

    total_cost = sum(change["cost"] for change in changes)
    latest_change_version = max(assignments.values())

    return {
        "current_version": current_version,
        "target_version": target_version,
        "releases": releases,
        "summary": {
            "total_cost": total_cost,
            "latest_change_version": latest_change_version,
        },
        "request": {
            "current_version": request["current_version"],
            "target_version": request["target_version"],
            "release_capacity": request["release_capacity"],
            "changes": request["changes"],
        },
    }
