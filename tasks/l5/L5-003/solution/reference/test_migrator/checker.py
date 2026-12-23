from collections import deque

from .errors import PlanError


def _is_nonempty_string(value):
    return isinstance(value, str) and value.strip() != ""


def _is_integer(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _require(condition, message):
    if not condition:
        raise PlanError(message)


def _check_task_cycle(task_map):
    dependents = {task_id: [] for task_id in task_map}
    remaining = {}

    for task_id, task in task_map.items():
        dependencies = set(task["depends_on"])
        remaining[task_id] = len(dependencies)
        for dependency in dependencies:
            dependents[dependency].append(task_id)

    queue = deque(
        sorted(
            task_id
            for task_id, count in remaining.items()
            if count == 0
        )
    )
    processed = 0

    while queue:
        current = queue.popleft()
        processed += 1
        for dependent in dependents[current]:
            remaining[dependent] -= 1
            if remaining[dependent] == 0:
                queue.append(dependent)

    _require(processed == len(task_map), "task dependency cycle detected")


def _recompute_greedy_waves(task_map, max_parallel):
    def build_rank(task_id):
        task = task_map[task_id]
        kind = task["kind"]

        if kind == "fixture":
            prefix = "fixture:"
            _require(
                task_id.startswith(prefix),
                f"invalid fixture task id: {task_id!r}",
            )
            return (0, task_id[len(prefix) :], 0)

        if kind in ("mock", "convert", "verify"):
            prefix = f"{kind}:"
            _require(
                task_id.startswith(prefix),
                f"invalid {kind} task id: {task_id!r}",
            )
            sub_order = {"mock": 0, "convert": 1, "verify": 2}[kind]
            return (1, task_id[len(prefix) :], sub_order)

        if kind == "ci-gate":
            return (2, "", 0)

        if kind == "cleanup":
            return (3, "", 0)

        raise PlanError(f"unknown task kind {kind!r}")

    build_sequence = sorted(task_map, key=build_rank)
    scheduled = set()
    computed_waves = []

    while len(scheduled) < len(task_map):
        candidates = []
        for task_id in build_sequence:
            if task_id in scheduled:
                continue
            dependencies = task_map[task_id]["depends_on"]
            if all(dep in scheduled for dep in dependencies):
                candidates.append(task_id)

        chosen = []
        owners = set()

        for task_id in candidates:
            if len(chosen) >= max_parallel:
                break
            owner = task_map[task_id]["owner"]
            if owner in owners:
                continue
            chosen.append(task_id)
            owners.add(owner)

        if not chosen:
            raise PlanError("unable to recompute deterministic waves")

        computed_waves.append(chosen)
        scheduled.update(chosen)

    return computed_waves


def check_plan(plan):
    _require(isinstance(plan, dict), "plan root must be an object")

    for field in ("repo", "tasks", "waves", "summary", "max_parallel"):
        _require(field in plan, f"plan is missing field {field!r}")

    _require(_is_nonempty_string(plan["repo"]), "repo must be non-empty")

    max_parallel = plan["max_parallel"]
    _require(
        _is_integer(max_parallel) and max_parallel >= 1,
        "max_parallel must be a positive integer",
    )

    tasks = plan["tasks"]
    _require(
        isinstance(tasks, list) and len(tasks) > 0,
        "tasks must be a non-empty array",
    )

    allowed_kinds = {
        "fixture",
        "mock",
        "convert",
        "verify",
        "ci-gate",
        "cleanup",
    }
    task_map = {}

    for index, task in enumerate(tasks):
        context = f"tasks[{index}]"
        _require(isinstance(task, dict), f"{context} must be an object")

        for field in (
            "id",
            "kind",
            "owner",
            "depends_on",
            "acceptance",
            "rollback_hint",
        ):
            _require(field in task, f"{context} is missing field {field!r}")

        task_id = task["id"]
        _require(
            _is_nonempty_string(task_id),
            f"{context}.id must be a non-empty string",
        )
        _require(task_id not in task_map, f"duplicate task id: {task_id!r}")

        kind = task["kind"]
        _require(
            kind in allowed_kinds,
            f"{context}.kind is unknown: {kind!r}",
        )
        _require(
            _is_nonempty_string(task["owner"]),
            f"{context}.owner must be a non-empty string",
        )

        dependencies = task["depends_on"]
        _require(
            isinstance(dependencies, list)
            and all(_is_nonempty_string(dep) for dep in dependencies),
            f"{context}.depends_on must be an array of task ids",
        )

        _require(
            task["acceptance"] is not None,
            f"{context}.acceptance must be present",
        )
        _require(
            _is_nonempty_string(task["rollback_hint"]),
            f"{context}.rollback_hint must be a non-empty string",
        )

        task_map[task_id] = task

    for task_id, task in task_map.items():
        for dependency in task["depends_on"]:
            _require(
                dependency in task_map,
                f"task {task_id!r} depends on missing task {dependency!r}",
            )

    _check_task_cycle(task_map)

    verify_ids = [
        task_id
        for task_id, task in task_map.items()
        if task["kind"] == "verify"
    ]
    ci_ids = [
        task_id
        for task_id, task in task_map.items()
        if task["kind"] == "ci-gate"
    ]
    cleanup_ids = [
        task_id
        for task_id, task in task_map.items()
        if task["kind"] == "cleanup"
    ]

    _require(len(verify_ids) > 0, "plan must contain verify tasks")
    _require(len(ci_ids) == 1, "plan must contain exactly one ci-gate task")
    _require(len(cleanup_ids) == 1, "plan must contain exactly one cleanup task")

    waves = plan["waves"]
    _require(
        isinstance(waves, list) and len(waves) > 0,
        "waves must be a non-empty array",
    )

    wave_index = {}

    for index, wave in enumerate(waves):
        _require(
            isinstance(wave, list) and len(wave) > 0,
            f"wave {index} must be a non-empty array",
        )
        _require(
            len(wave) <= max_parallel,
            f"wave {index} exceeds max_parallel",
        )

        owners_in_wave = set()
        for task_id in wave:
            _require(
                isinstance(task_id, str) and task_id in task_map,
                f"wave {index} contains unknown task {task_id!r}",
            )
            _require(
                task_id not in wave_index,
                f"task {task_id!r} appears in more than one wave",
            )

            owner = task_map[task_id]["owner"]
            _require(
                owner not in owners_in_wave,
                f"wave {index} has duplicate owner {owner!r}",
            )
            owners_in_wave.add(owner)
            wave_index[task_id] = index

    _require(
        set(wave_index) == set(task_map),
        "waves must contain every task exactly once",
    )

    for task_id, task in task_map.items():
        current_wave = wave_index[task_id]
        for dependency in set(task["depends_on"]):
            _require(
                wave_index[dependency] < current_wave,
                f"task {task_id!r} appears before dependency {dependency!r}",
            )

    ci_id = ci_ids[0]
    ci_wave = wave_index[ci_id]
    ci_dependencies = set(task_map[ci_id]["depends_on"])

    for verify_id in verify_ids:
        _require(
            wave_index[verify_id] < ci_wave,
            f"verify task {verify_id!r} is not before ci-gate",
        )
        _require(
            verify_id in ci_dependencies,
            f"ci-gate does not depend on verify task {verify_id!r}",
        )

    cleanup_id = cleanup_ids[0]
    _require(
        wave_index[cleanup_id] == len(waves) - 1,
        "cleanup task must be in the final wave",
    )
    _require(
        ci_id in task_map[cleanup_id]["depends_on"],
        "cleanup task must depend on ci-gate",
    )

    summary = plan["summary"]
    _require(isinstance(summary, dict), "summary must be an object")

    for field in ("task_count", "wave_count", "file_count"):
        _require(field in summary, f"summary is missing field {field!r}")
        _require(
            _is_integer(summary[field]) and summary[field] >= 0,
            f"summary.{field} must be a non-negative integer",
        )

    _require(
        summary["task_count"] == len(task_map),
        "summary.task_count does not match tasks",
    )
    _require(
        summary["wave_count"] == len(waves),
        "summary.wave_count does not match waves",
    )
    _require(
        summary["file_count"] == len(verify_ids),
        "summary.file_count does not match verify tasks",
    )

    computed_waves = _recompute_greedy_waves(task_map, max_parallel)
    _require(
        len(computed_waves) == len(waves),
        "wave count does not match deterministic greedy schedule",
    )

    for index, (computed, actual) in enumerate(
        zip(computed_waves, waves)
    ):
        _require(
            set(computed) == set(actual),
            f"wave {index} does not match deterministic greedy schedule",
        )
