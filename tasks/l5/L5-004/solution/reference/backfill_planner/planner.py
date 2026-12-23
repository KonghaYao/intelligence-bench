import heapq

from .errors import (
    InvalidSpecError,
    TableDependencyCycleError,
    UnknownTableError,
)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def _validate_spec(spec):
    if not isinstance(spec, dict):
        raise InvalidSpecError("spec must be a JSON object")

    job = spec.get("job")
    if not _is_nonempty_string(job):
        raise InvalidSpecError("job must be a non-empty string")

    max_parallel = spec.get("max_parallel")
    if not _is_int(max_parallel) or max_parallel < 1:
        raise InvalidSpecError("max_parallel must be an integer >= 1")

    tables = spec.get("tables")
    if not isinstance(tables, list) or not tables:
        raise InvalidSpecError("tables must be a non-empty array")

    normalized = []
    names = set()

    for index, item in enumerate(tables):
        label = "tables[%d]" % index
        if not isinstance(item, dict):
            raise InvalidSpecError("%s must be an object" % label)

        name = item.get("name")
        if not _is_nonempty_string(name):
            raise InvalidSpecError("%s.name must be a non-empty string" % label)
        if name in names:
            raise InvalidSpecError("duplicate table name: %s" % name)
        names.add(name)

        rows = item.get("rows")
        if not _is_int(rows) or rows < 1:
            raise InvalidSpecError("table %s rows must be a positive integer" % name)

        partition_size = item.get("partition_size")
        if not _is_int(partition_size) or partition_size < 1:
            raise InvalidSpecError(
                "table %s partition_size must be a positive integer" % name
            )

        depends_on = item.get("depends_on")
        if not isinstance(depends_on, list):
            raise InvalidSpecError("table %s depends_on must be an array" % name)
        normalized_dependencies = []
        seen_dependencies = set()
        for dependency in depends_on:
            if not _is_nonempty_string(dependency):
                raise InvalidSpecError(
                    "table %s depends_on entries must be non-empty strings" % name
                )
            if dependency in seen_dependencies:
                raise InvalidSpecError(
                    "table %s has duplicate dependency %s" % (name, dependency)
                )
            seen_dependencies.add(dependency)
            normalized_dependencies.append(dependency)

        keys = item.get("keys")
        if not isinstance(keys, list) or not keys:
            raise InvalidSpecError("table %s keys must be a non-empty array" % name)
        normalized_keys = []
        seen_keys = set()
        for key in keys:
            if not _is_nonempty_string(key):
                raise InvalidSpecError(
                    "table %s keys entries must be non-empty strings" % name
                )
            if key in seen_keys:
                raise InvalidSpecError(
                    "table %s has duplicate key column %s" % (name, key)
                )
            seen_keys.add(key)
            normalized_keys.append(key)

        normalized.append(
            {
                "name": name,
                "rows": rows,
                "partition_size": partition_size,
                "depends_on": normalized_dependencies,
                "keys": normalized_keys,
            }
        )

    for table in normalized:
        for dependency in table["depends_on"]:
            if dependency not in names:
                raise UnknownTableError(
                    "table %s depends on unknown table %s"
                    % (table["name"], dependency)
                )

    _assert_table_graph_is_acyclic(normalized)

    return job, max_parallel, normalized


def _assert_table_graph_is_acyclic(tables):
    indegree = {table["name"]: len(table["depends_on"]) for table in tables}
    dependents = {table["name"]: [] for table in tables}

    for table in tables:
        for dependency in table["depends_on"]:
            dependents[dependency].append(table["name"])

    ready = [name for name, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    visited = 0

    while ready:
        current = heapq.heappop(ready)
        visited += 1
        for dependent in dependents[current]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(ready, dependent)

    if visited != len(tables):
        raise TableDependencyCycleError("table dependencies contain a cycle")


def _topological_order(tasks):
    task_ids = {task["id"] for task in tasks}
    if len(task_ids) != len(tasks):
        raise InvalidSpecError("generated task ids are not unique")

    indegree = {}
    dependents = {task_id: [] for task_id in task_ids}

    for task in tasks:
        task_id = task["id"]
        dependencies = task["depends_on"]
        for dependency in dependencies:
            if dependency not in task_ids:
                raise InvalidSpecError(
                    "task %s references missing dependency %s"
                    % (task_id, dependency)
                )
            dependents[dependency].append(task_id)
        indegree[task_id] = len(dependencies)

    ready = [task_id for task_id, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    ordered = []

    while ready:
        current = heapq.heappop(ready)
        ordered.append(current)
        for dependent in dependents[current]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(ready, dependent)

    if len(ordered) != len(tasks):
        raise TableDependencyCycleError("generated task graph contains a cycle")

    return ordered


def build_plan(spec):
    job, max_parallel, tables = _validate_spec(spec)

    tasks = []
    partition_count = 0

    for table in tables:
        name = table["name"]
        rows = table["rows"]
        partition_size = table["partition_size"]
        upstream_tables = table["depends_on"]

        preflight_id = "preflight:%s" % name
        tasks.append(
            {
                "id": preflight_id,
                "table": name,
                "kind": "preflight",
                "depends_on": [],
                "max_attempts": 3,
                "idempotency_key": "%s:%s:preflight" % (job, name),
                "command": "preflight check for table %s" % name,
                "acceptance": "preflight check for table %s passes" % name,
            }
        )

        partition_ids = []
        sequence = 0
        start = 0
        while start < rows:
            sequence += 1
            end = min(start + partition_size, rows)
            partition_id = "part:%s:%04d" % (name, sequence)
            partition_ids.append(partition_id)

            dependencies = [preflight_id]
            dependencies.extend("verify:%s" % upstream for upstream in upstream_tables)

            tasks.append(
                {
                    "id": partition_id,
                    "table": name,
                    "kind": "partition",
                    "start": start,
                    "end": end,
                    "depends_on": dependencies,
                    "max_attempts": 3,
                    "idempotency_key": "%s:%s:%d:%d" % (job, name, start, end),
                    "command": "backfill table %s range [%d,%d)" % (name, start, end),
                    "acceptance": "rows in [%d,%d) are present in table %s"
                    % (start, end, name),
                }
            )

            partition_count += 1
            start = end

        verify_id = "verify:%s" % name
        tasks.append(
            {
                "id": verify_id,
                "table": name,
                "kind": "verify",
                "depends_on": list(partition_ids),
                "max_attempts": 3,
                "idempotency_key": "%s:%s:verify" % (job, name),
                "command": "verify table %s" % name,
                "acceptance": "table %s passes verification" % name,
            }
        )

    tasks.sort(key=lambda task: task["id"])
    order = _topological_order(tasks)

    return {
        "job": job,
        "max_parallel": max_parallel,
        "tasks": tasks,
        "topological_order": order,
        "summary": {
            "task_count": len(tasks),
            "partition_count": partition_count,
            "table_count": len(tables),
        },
    }
