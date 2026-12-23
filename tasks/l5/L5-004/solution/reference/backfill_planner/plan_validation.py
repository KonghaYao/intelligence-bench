from .errors import InvalidPlanError


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def validate_plan(plan):
    if not isinstance(plan, dict):
        raise InvalidPlanError("plan must be a JSON object")

    if not _is_nonempty_string(plan.get("job")):
        raise InvalidPlanError("job must be a non-empty string")

    max_parallel = plan.get("max_parallel")
    if not _is_int(max_parallel) or max_parallel < 1:
        raise InvalidPlanError("max_parallel must be an integer >= 1")

    tasks = plan.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise InvalidPlanError("tasks must be a non-empty array")

    task_map = {}
    for index, task in enumerate(tasks):
        label = "tasks[%d]" % index
        if not isinstance(task, dict):
            raise InvalidPlanError("%s must be an object" % label)

        task_id = task.get("id")
        if not _is_nonempty_string(task_id):
            raise InvalidPlanError("%s.id must be a non-empty string" % label)
        if task_id in task_map:
            raise InvalidPlanError("duplicate task id: %s" % task_id)

        for field in ("kind", "table", "idempotency_key", "command", "acceptance"):
            if not _is_nonempty_string(task.get(field)):
                raise InvalidPlanError(
                    "task %s field %s must be a non-empty string" % (task_id, field)
                )

        if task["kind"] not in ("preflight", "partition", "verify"):
            raise InvalidPlanError("task %s has an unknown kind" % task_id)

        max_attempts = task.get("max_attempts")
        if not _is_int(max_attempts) or max_attempts < 1:
            raise InvalidPlanError(
                "task %s max_attempts must be an integer >= 1" % task_id
            )

        dependencies = task.get("depends_on")
        if not isinstance(dependencies, list):
            raise InvalidPlanError("task %s depends_on must be an array" % task_id)

        seen_dependencies = set()
        for dependency in dependencies:
            if not _is_nonempty_string(dependency):
                raise InvalidPlanError(
                    "task %s has an invalid dependency entry" % task_id
                )
            if dependency in seen_dependencies:
                raise InvalidPlanError(
                    "task %s has duplicate dependency %s" % (task_id, dependency)
                )
            seen_dependencies.add(dependency)

        if task["kind"] == "partition":
            start = task.get("start")
            end = task.get("end")
            if not _is_int(start) or not _is_int(end) or start < 0 or end <= start:
                raise InvalidPlanError(
                    "partition task %s has an invalid start/end range" % task_id
                )

        task_map[task_id] = task

    for task_id, task in task_map.items():
        for dependency in task["depends_on"]:
            if dependency not in task_map:
                raise InvalidPlanError(
                    "task %s references missing dependency %s"
                    % (task_id, dependency)
                )

    topological_order = plan.get("topological_order")
    if not isinstance(topological_order, list) or not topological_order:
        raise InvalidPlanError("topological_order must be a non-empty array")

    seen_order = set()
    for task_id in topological_order:
        if not _is_nonempty_string(task_id):
            raise InvalidPlanError("topological_order contains an invalid task id")
        if task_id in seen_order:
            raise InvalidPlanError(
                "topological_order contains duplicate task id %s" % task_id
            )
        if task_id not in task_map:
            raise InvalidPlanError(
                "topological_order references unknown task %s" % task_id
            )
        seen_order.add(task_id)

    if len(topological_order) != len(task_map) or seen_order != set(task_map):
        raise InvalidPlanError("topological_order does not contain every task exactly once")

    positions = {task_id: position for position, task_id in enumerate(topological_order)}
    for task_id, task in task_map.items():
        for dependency in task["depends_on"]:
            if positions[dependency] >= positions[task_id]:
                raise InvalidPlanError(
                    "topological_order violates dependency %s -> %s"
                    % (dependency, task_id)
                )

    return task_map, list(topological_order)
