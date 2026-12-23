from collections import deque
from heapq import heapify, heappop, heappush


CANONICAL_CHECKS = ("unit", "integration", "security", "docs")
ALLOWED_CHECKS = set(CANONICAL_CHECKS)


class PlannerError(Exception):
    def __init__(self, code, message):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def _invalid(message):
    raise PlannerError("INVALID_INPUT", message)


def _is_nonempty_string(value):
    return isinstance(value, str) and value.strip() != ""


def _is_positive_int(value):
    return type(value) is int and value > 0


def _require_exact_fields(value, fields, location):
    if not isinstance(value, dict):
        _invalid(f"{location} must be an object")

    missing = [name for name in fields if name not in value]
    if missing:
        _invalid(f"{location} missing field(s): {', '.join(missing)}")

    extra = [name for name in value.keys() if name not in fields]
    if extra:
        _invalid(f"{location} has illegal field(s): {', '.join(extra)}")


def validate_spec(raw):
    _require_exact_fields(
        raw,
        ("project", "deadline_day", "teams", "items"),
        "spec",
    )

    project = raw["project"]
    if not _is_nonempty_string(project):
        _invalid("project must be a non-empty string")

    deadline_day = raw["deadline_day"]
    if not _is_positive_int(deadline_day):
        _invalid("deadline_day must be a positive integer")

    raw_teams = raw["teams"]
    if not isinstance(raw_teams, list) or not raw_teams:
        _invalid("teams must be a non-empty array")

    team_caps = {}
    for index, raw_team in enumerate(raw_teams):
        location = f"teams[{index}]"
        _require_exact_fields(raw_team, ("name", "capacity_per_day"), location)

        team_name = raw_team["name"]
        if not _is_nonempty_string(team_name):
            _invalid(f"{location}.name must be a non-empty string")
        if team_name in team_caps:
            raise PlannerError(
                "DUPLICATE_ITEM",
                f"duplicate team name '{team_name}'",
            )

        capacity = raw_team["capacity_per_day"]
        if not _is_positive_int(capacity):
            _invalid(f"{location}.capacity_per_day must be a positive integer")

        team_caps[team_name] = capacity

    raw_items = raw["items"]
    if not isinstance(raw_items, list) or not raw_items:
        _invalid("items must be a non-empty array")

    items = []
    item_names = set()

    for index, raw_item in enumerate(raw_items):
        location = f"items[{index}]"
        _require_exact_fields(
            raw_item,
            (
                "name",
                "team",
                "estimate_hours",
                "depends_on",
                "required_checks",
            ),
            location,
        )

        name = raw_item["name"]
        if not _is_nonempty_string(name):
            _invalid(f"{location}.name must be a non-empty string")
        if name in item_names:
            raise PlannerError(
                "DUPLICATE_ITEM",
                f"duplicate item name '{name}'",
            )
        item_names.add(name)

        team = raw_item["team"]
        if not _is_nonempty_string(team):
            _invalid(f"{location}.team must be a non-empty string")
        if team not in team_caps:
            raise PlannerError(
                "UNKNOWN_TEAM",
                f"item '{name}' references unknown team '{team}'",
            )

        estimate_hours = raw_item["estimate_hours"]
        if not _is_positive_int(estimate_hours):
            _invalid(f"{location}.estimate_hours must be a positive integer")

        depends_raw = raw_item["depends_on"]
        if not isinstance(depends_raw, list):
            _invalid(f"{location}.depends_on must be an array")

        depends_on = []
        seen_dependencies = set()
        for dep_index, dependency in enumerate(depends_raw):
            if not _is_nonempty_string(dependency):
                _invalid(
                    f"{location}.depends_on[{dep_index}] must be a non-empty string"
                )
            if dependency not in seen_dependencies:
                depends_on.append(dependency)
                seen_dependencies.add(dependency)

        checks_raw = raw_item["required_checks"]
        if not isinstance(checks_raw, list) or not checks_raw:
            _invalid(f"{location}.required_checks must be a non-empty array")

        required_checks = []
        seen_checks = set()
        for check_index, check in enumerate(checks_raw):
            if not isinstance(check, str) or check not in ALLOWED_CHECKS:
                _invalid(
                    f"{location}.required_checks[{check_index}] is an unknown check"
                )
            if check in seen_checks:
                _invalid(
                    f"{location}.required_checks contains duplicate check '{check}'"
                )
            required_checks.append(check)
            seen_checks.add(check)

        items.append(
            {
                "name": name,
                "team": team,
                "estimate_hours": estimate_hours,
                "depends_on": depends_on,
                "required_checks": required_checks,
            }
        )

    for item in items:
        for dependency in item["depends_on"]:
            if dependency not in item_names:
                _invalid(
                    f"item '{item['name']}' depends on unknown item '{dependency}'"
                )

    indegree = {item["name"]: len(item["depends_on"]) for item in items}
    dependents = {item["name"]: [] for item in items}
    for item in items:
        for dependency in item["depends_on"]:
            dependents[dependency].append(item["name"])

    queue = deque(
        item["name"] for item in items if indegree[item["name"]] == 0
    )
    visited = 0
    while queue:
        current = queue.popleft()
        visited += 1
        for dependent in dependents[current]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                queue.append(dependent)

    if visited != len(items):
        raise PlannerError("DEPENDENCY_CYCLE", "item dependencies contain a cycle")

    return {
        "project": project,
        "deadline_day": deadline_day,
        "team_caps": team_caps,
        "items": items,
    }


def _create_tasks(spec):
    team_caps = spec["team_caps"]
    items = spec["items"]

    task_by_id = {}
    item_task_ids = {}
    priority_order = []

    for item in items:
        item_name = item["name"]
        estimate = item["estimate_hours"]
        impl_hours = (3 * estimate + 4) // 5
        remaining_hours = estimate - impl_hours

        requested = set(item["required_checks"])
        checks = [kind for kind in CANONICAL_CHECKS if kind in requested]
        check_count = len(checks)

        if remaining_hours < check_count:
            raise PlannerError(
                "INVALID_ESTIMATE",
                f"item '{item_name}' leaves {remaining_hours} hour(s) for "
                f"{check_count} required check(s)",
            )

        base_hours, extra_count = divmod(remaining_hours, check_count)

        impl_id = f"impl:{item_name}"
        impl_task = {
            "id": impl_id,
            "item": item_name,
            "kind": "impl",
            "team": item["team"],
            "hours": impl_hours,
            "depends_on": [],
        }
        task_by_id[impl_id] = impl_task
        priority_order.append(impl_id)

        ids_for_item = [impl_id]
        for check_index, kind in enumerate(checks):
            check_hours = base_hours + (1 if check_index < extra_count else 0)
            check_id = f"check:{item_name}:{kind}"
            check_task = {
                "id": check_id,
                "item": item_name,
                "kind": "check",
                "team": item["team"],
                "hours": check_hours,
                "depends_on": [],
            }
            task_by_id[check_id] = check_task
            priority_order.append(check_id)
            ids_for_item.append(check_id)

        item_task_ids[item_name] = ids_for_item

    for item in items:
        item_name = item["name"]
        impl_id = f"impl:{item_name}"

        all_dependency_task_ids = []
        for dependency_item in item["depends_on"]:
            all_dependency_task_ids.extend(item_task_ids[dependency_item])
        task_by_id[impl_id]["depends_on"] = sorted(
            set(all_dependency_task_ids)
        )

        for check_id in item_task_ids[item_name][1:]:
            task_by_id[check_id]["depends_on"] = [impl_id]

    for task_id in priority_order:
        task = task_by_id[task_id]
        capacity = team_caps[task["team"]]
        if task["hours"] > capacity:
            raise PlannerError(
                "TASK_TOO_LARGE",
                f"task '{task_id}' needs {task['hours']} hour(s), which exceeds "
                f"team '{task['team']}' capacity {capacity}",
            )

    return task_by_id, item_task_ids, priority_order


def _schedule_tasks(task_by_id, priority_order, team_caps):
    start_days = {}
    finish_days = {}
    unscheduled = len(priority_order)
    day = 1

    while unscheduled > 0:
        remaining = dict(team_caps)

        for task_id in priority_order:
            if task_id in finish_days:
                continue

            task = task_by_id[task_id]
            ready = True
            for dependency_id in task["depends_on"]:
                dependency_finish = finish_days.get(dependency_id)
                if dependency_finish is None or dependency_finish >= day:
                    ready = False
                    break

            if not ready:
                continue

            team = task["team"]
            if task["hours"] > remaining[team]:
                continue

            remaining[team] -= task["hours"]
            start_days[task_id] = day
            finish_days[task_id] = day
            unscheduled -= 1

        day += 1

    return start_days, finish_days


def _critical_path(task_by_id):
    task_ids = sorted(task_by_id.keys())
    indegree = {
        task_id: len(task_by_id[task_id]["depends_on"])
        for task_id in task_ids
    }
    successors = {task_id: [] for task_id in task_ids}

    for task_id in task_ids:
        for dependency_id in task_by_id[task_id]["depends_on"]:
            successors[dependency_id].append(task_id)

    ready = [task_id for task_id in task_ids if indegree[task_id] == 0]
    heapify(ready)
    topological_order = []

    while ready:
        current = heappop(ready)
        topological_order.append(current)
        for successor in successors[current]:
            indegree[successor] -= 1
            if indegree[successor] == 0:
                heappush(ready, successor)

    if len(topological_order) != len(task_ids):
        raise PlannerError("DEPENDENCY_CYCLE", "task dependencies contain a cycle")

    path_hours = {}
    path_ids = {}

    for task_id in topological_order:
        task_hours = task_by_id[task_id]["hours"]
        dependencies = task_by_id[task_id]["depends_on"]

        if not dependencies:
            path_hours[task_id] = task_hours
            path_ids[task_id] = (task_id,)
            continue

        best_hours = None
        best_path = None
        for dependency_id in dependencies:
            candidate_hours = path_hours[dependency_id] + task_hours
            candidate_path = path_ids[dependency_id] + (task_id,)

            if (
                best_hours is None
                or candidate_hours > best_hours
                or (
                    candidate_hours == best_hours
                    and candidate_path < best_path
                )
            ):
                best_hours = candidate_hours
                best_path = candidate_path

        path_hours[task_id] = best_hours
        path_ids[task_id] = best_path

    best_hours = None
    best_path = None
    for task_id in topological_order:
        candidate_hours = path_hours[task_id]
        candidate_path = path_ids[task_id]
        if (
            best_hours is None
            or candidate_hours > best_hours
            or (candidate_hours == best_hours and candidate_path < best_path)
        ):
            best_hours = candidate_hours
            best_path = candidate_path

    return list(best_path), best_hours


def build_plan(spec):
    task_by_id, item_task_ids, priority_order = _create_tasks(spec)
    start_days, finish_days = _schedule_tasks(
        task_by_id,
        priority_order,
        spec["team_caps"],
    )

    critical_path, critical_path_hours = _critical_path(task_by_id)
    project_finish_day = max(finish_days.values())
    deadline_day = spec["deadline_day"]
    feasible = project_finish_day <= deadline_day

    output_tasks = []
    for task_id in sorted(task_by_id.keys()):
        task = task_by_id[task_id]
        output_tasks.append(
            {
                "id": task["id"],
                "item": task["item"],
                "kind": task["kind"],
                "team": task["team"],
                "hours": task["hours"],
                "depends_on": list(task["depends_on"]),
                "start_day": start_days[task_id],
                "finish_day": finish_days[task_id],
            }
        )

    violations = []
    if not feasible:
        violations.append(
            "DEADLINE_EXCEEDED: "
            f"project_finish_day={project_finish_day}, "
            f"deadline_day={deadline_day}"
        )

    return {
        "project": spec["project"],
        "deadline_day": deadline_day,
        "tasks": output_tasks,
        "critical_path": critical_path,
        "critical_path_hours": critical_path_hours,
        "project_finish_day": project_finish_day,
        "feasible": feasible,
        "violations": violations,
        "summary": {
            "task_count": len(output_tasks),
            "item_count": len(spec["items"]),
            "team_count": len(spec["team_caps"]),
        },
    }
