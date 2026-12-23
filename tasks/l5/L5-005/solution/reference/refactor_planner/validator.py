import json

from .topology import TopologyError, compute_stages, topological_order


class PlanValidationError(Exception):
    """Raised when a generated plan is internally inconsistent."""


def _fail(message):
    raise PlanValidationError(message)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def load_plan_file(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        _fail("cannot read plan JSON: {}".format(exc))
    validate_plan(data)


def validate_plan(plan):
    if not isinstance(plan, dict):
        _fail("plan root must be an object")

    project = plan.get("project")
    if not isinstance(project, str) or not project.strip():
        _fail("project must be a non-empty string")

    components = plan.get("components")
    tasks = plan.get("tasks")
    stages = plan.get("stages")
    plan_order = plan.get("topological_order")
    summary = plan.get("summary")

    if not isinstance(components, list) or not components:
        _fail("components must be a non-empty array")
    if not isinstance(tasks, list) or not tasks:
        _fail("tasks must be a non-empty array")
    if not isinstance(stages, list):
        _fail("stages must be an array")
    if not isinstance(plan_order, list):
        _fail("topological_order must be an array")
    if not isinstance(summary, dict):
        _fail("summary must be an object")

    component_map = {}
    all_component_modules = []
    for index, component in enumerate(components):
        if not isinstance(component, dict):
            _fail("components[{}] must be an object".format(index))

        component_id = component.get("component_id")
        members = component.get("modules")
        cyclic = component.get("cyclic")

        if not isinstance(component_id, str) or not component_id:
            _fail("component_id must be a non-empty string")
        if component_id in component_map:
            _fail("duplicate component_id: {}".format(component_id))
        if not isinstance(members, list) or not members:
            _fail("component {} modules must be a non-empty array".format(component_id))
        if any(not isinstance(member, str) or not member for member in members):
            _fail("component {} has an invalid module member".format(component_id))
        if len(set(members)) != len(members):
            _fail("component {} has duplicate module members".format(component_id))
        if component_id != min(members):
            _fail("component_id {} is not the minimum member".format(component_id))
        if not isinstance(cyclic, bool):
            _fail("component {} cyclic must be boolean".format(component_id))
        if len(members) > 1 and not cyclic:
            _fail("multi-module component {} must be cyclic".format(component_id))

        component_map[component_id] = {
            "component_id": component_id,
            "modules": list(members),
            "cyclic": cyclic,
        }
        all_component_modules.extend(members)

    if len(set(all_component_modules)) != len(all_component_modules):
        _fail("a module belongs to more than one component")

    task_map = {}
    input_task_order = []
    required_task_fields = {
        "id",
        "kind",
        "owner",
        "modules",
        "depends_on",
        "moves",
        "acceptance",
        "rollback",
    }
    valid_kinds = {"move", "compat", "verify", "repoint", "cleanup"}

    for index, task in enumerate(tasks):
        if not isinstance(task, dict):
            _fail("tasks[{}] must be an object".format(index))
        if not required_task_fields.issubset(set(task)):
            _fail("tasks[{}] is missing required fields".format(index))

        task_id = task.get("id")
        kind = task.get("kind")
        owner = task.get("owner")
        task_modules = task.get("modules")
        depends_on = task.get("depends_on")
        moves = task.get("moves")
        acceptance = task.get("acceptance")
        rollback = task.get("rollback")

        if not isinstance(task_id, str) or not task_id:
            _fail("task id must be a non-empty string")
        if task_id in task_map:
            _fail("duplicate task id: {}".format(task_id))
        if kind not in valid_kinds:
            _fail("task {} has invalid kind".format(task_id))
        if not isinstance(owner, str) or not owner.strip():
            _fail("task {} owner must be a non-empty string".format(task_id))
        if not isinstance(task_modules, list) or any(
            not isinstance(value, str) for value in task_modules
        ):
            _fail("task {} modules must be an array of strings".format(task_id))
        if not isinstance(depends_on, list) or any(
            not isinstance(value, str) for value in depends_on
        ):
            _fail("task {} depends_on must be an array of strings".format(task_id))
        if len(set(depends_on)) != len(depends_on):
            _fail("task {} has duplicate dependencies".format(task_id))
        if task_id in depends_on:
            _fail("task {} depends on itself".format(task_id))
        if not isinstance(acceptance, str):
            _fail("task {} acceptance must be a string".format(task_id))
        if not isinstance(rollback, str):
            _fail("task {} rollback must be a string".format(task_id))

        if kind == "move":
            if not isinstance(moves, dict) or set(moves.keys()) != {"from", "to"}:
                _fail("move task {} moves must contain from and to".format(task_id))
            move_from = moves.get("from")
            move_to = moves.get("to")
            if not isinstance(move_from, list) or not isinstance(move_to, list):
                _fail("move task {} from/to must be arrays".format(task_id))
            if not move_from or len(move_from) != len(move_to):
                _fail("move task {} has mismatched from/to arrays".format(task_id))
            if any(not isinstance(value, str) or not value for value in move_from):
                _fail("move task {} has invalid from values".format(task_id))
            if any(not isinstance(value, str) or not value for value in move_to):
                _fail("move task {} has invalid to values".format(task_id))
            if len(set(move_to)) != len(move_to):
                _fail("move task {} has duplicate destinations".format(task_id))
        else:
            if not isinstance(moves, list) or moves != []:
                _fail("non-move task {} moves must be an empty array".format(task_id))

        input_task_order.append(task_id)
        task_map[task_id] = task

    if input_task_order != sorted(input_task_order):
        _fail("tasks must be sorted by id")

    verify_ids = set()
    repoint_ids = set()
    cleanup_ids = []

    for task in tasks:
        task_id = task["id"]
        kind = task["kind"]

        if kind in ("move", "compat", "verify"):
            prefix = kind + ":"
            if not task_id.startswith(prefix):
                _fail("task {} id does not match kind".format(task_id))
            component_id = task_id[len(prefix) :]
            if component_id not in component_map:
                _fail("task {} references unknown component".format(task_id))

            expected_members = sorted(component_map[component_id]["modules"])
            if sorted(task["modules"]) != expected_members:
                _fail("task {} modules do not match component members".format(task_id))

            if kind == "move":
                move_from = task["moves"]["from"]
                if sorted(move_from) != expected_members:
                    _fail("move task {} from array does not match component".format(task_id))
                if sorted(expected_members) != sorted(set(expected_members)):
                    _fail("component {} has duplicate members".format(component_id))

        elif kind == "repoint":
            prefix = "repoint:"
            if not task_id.startswith(prefix):
                _fail("repoint task id must start with repoint:")
            module_id = task_id[len(prefix) :]
            if not module_id:
                _fail("repoint task is missing module id")
            if module_id in component_map:
                _fail("repoint caller {} must not be a migrated component".format(module_id))
            if module_id in all_component_modules:
                _fail("repoint caller {} must not be migrated".format(module_id))
            if task["modules"] != [module_id]:
                _fail("repoint task {} modules must contain only {}".format(task_id, module_id))
            repoint_ids.add(task_id)

        elif kind == "cleanup":
            if task_id != "cleanup-shims":
                _fail("cleanup task id must be cleanup-shims")
            cleanup_ids.append(task_id)

        if kind == "verify":
            verify_ids.add(task_id)

    if len(cleanup_ids) != 1:
        _fail("exactly one cleanup-shims task is required")
    cleanup_id = cleanup_ids[0]

    for component_id in component_map:
        for prefix in ("move:", "compat:", "verify:"):
            expected_id = prefix + component_id
            if expected_id not in task_map:
                _fail("missing task {} for component {}".format(expected_id, component_id))

    for task in tasks:
        task_id = task["id"]
        for dependency in task["depends_on"]:
            if dependency not in task_map:
                _fail("task {} depends on unknown task {}".format(task_id, dependency))

    for task in tasks:
        task_id = task["id"]
        kind = task["kind"]
        dependencies = task["depends_on"]

        if kind == "move":
            component_id = task_id[len("move:") :]
            for dependency in dependencies:
                if not dependency.startswith("compat:"):
                    _fail("move task {} may only depend on compat tasks".format(task_id))
                upstream = dependency[len("compat:") :]
                if upstream not in component_map:
                    _fail("move task {} depends on unknown component".format(task_id))
                if upstream == component_id:
                    _fail("move task {} depends on its own compat task".format(task_id))
                if task_map[dependency]["kind"] != "compat":
                    _fail("move task {} dependency {} is not compat".format(task_id, dependency))

        elif kind == "compat":
            component_id = task_id[len("compat:") :]
            expected = ["move:" + component_id]
            if dependencies != expected:
                _fail("compat task {} must depend only on {}".format(task_id, expected[0]))

        elif kind == "verify":
            component_id = task_id[len("verify:") :]
            expected = ["compat:" + component_id]
            if dependencies != expected:
                _fail("verify task {} must depend only on {}".format(task_id, expected[0]))

        elif kind == "repoint":
            if not dependencies:
                _fail("repoint task {} must depend on at least one compat task".format(task_id))
            for dependency in dependencies:
                if not dependency.startswith("compat:"):
                    _fail("repoint task {} may only depend on compat tasks".format(task_id))
                upstream = dependency[len("compat:") :]
                if upstream not in component_map:
                    _fail("repoint task {} depends on unknown component".format(task_id))
                if task_map[dependency]["kind"] != "compat":
                    _fail("repoint task {} dependency {} is not compat".format(task_id, dependency))

        elif kind == "cleanup":
            required_dependencies = verify_ids | repoint_ids
            if set(dependencies) != required_dependencies:
                _fail(
                    "cleanup-shims must depend on all verify and repoint tasks"
                )

    try:
        expected_order = topological_order(tasks)
    except TopologyError as exc:
        _fail(str(exc))

    if plan_order != expected_order:
        _fail("topological_order is not the lexicographic topological order")

    try:
        expected_stages = compute_stages(tasks, expected_order)
    except Exception as exc:
        _fail("cannot compute stages: {}".format(exc))

    if stages != expected_stages:
        _fail("stages are inconsistent with task dependencies")

    position = {task_id: index for index, task_id in enumerate(expected_order)}
    cleanup_position = position.get(cleanup_id)
    if cleanup_position is None:
        _fail("cleanup-shims is missing from topological order")
    for dependency in verify_ids | repoint_ids:
        if position[dependency] >= cleanup_position:
            _fail("cleanup-shims must occur after all verify and repoint tasks")

    component_count = len(components)
    cyclic_component_count = sum(
        1 for component in components if component["cyclic"]
    )
    task_count = len(tasks)
    max_parallelism = max(len(stage) for stage in expected_stages) if expected_stages else 0

    module_count = summary.get("module_count")
    if not _is_int(module_count) or module_count <= 0:
        _fail("summary.module_count must be a positive integer")
    for field in (
        "component_count",
        "cyclic_component_count",
        "task_count",
        "max_parallelism",
    ):
        if not _is_int(summary.get(field)):
            _fail("summary.{} must be an integer".format(field))

    if summary.get("component_count") != component_count:
        _fail("summary.component_count does not match components")
    if summary.get("cyclic_component_count") != cyclic_component_count:
        _fail("summary.cyclic_component_count does not match components")
    if summary.get("task_count") != task_count:
        _fail("summary.task_count does not match tasks")
    if summary.get("max_parallelism") != max_parallelism:
        _fail("summary.max_parallelism does not match stages")

    known_modules = set(all_component_modules)
    for repoint_id in repoint_ids:
        known_modules.add(repoint_id[len("repoint:") :])
    if module_count < len(known_modules):
        _fail("summary.module_count is smaller than the represented modules")

    return True
