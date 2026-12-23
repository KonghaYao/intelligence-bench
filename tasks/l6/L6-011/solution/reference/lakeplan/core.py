import heapq

from .common import (
    LakePlanError,
    apply_table_step,
    check_compatibility,
    initial_reader_types,
    initial_table_states,
)


def _prepare(catalog, policy):
    upgrades = policy.get("reader_upgrades", [])
    catalog_readers = catalog["readers"]

    for upgrade in upgrades:
        if upgrade["reader"] not in catalog_readers:
            raise LakePlanError("UNKNOWN_READER", f"reader upgrade {upgrade['id']} references unknown reader {upgrade['reader']}")

    table_map = {table["name"]: table for table in catalog["tables"]}
    current = {
        table["name"]: {column["name"]: column["type"] for column in table["columns"]}
        for table in catalog["tables"]
    }

    tasks = []
    edge_map = {}
    introduced = []

    def add_edge(pred, succ, lag):
        key = (pred, succ)
        old = edge_map.get(key)
        if old is None or lag > old:
            edge_map[key] = lag

    for change in policy["changes"]:
        change_id = change["id"]
        table_name = change["table"]
        op = change["op"]

        if table_name not in table_map:
            raise LakePlanError("COLUMN_NOT_FOUND", f"change {change_id} references unknown table {table_name}")

        columns = current[table_name]

        if op == "add":
            column_name = change["column"]
            type_name = change["type"]
            if column_name in columns:
                raise LakePlanError("COLUMN_CONFLICT", f"column {table_name}.{column_name} already exists")
            columns[column_name] = type_name
            step_id = f"{change_id}:expand"
            tasks.append({
                "id": step_id,
                "kind": "expand",
                "table": table_name,
                "change": change_id,
                "cost": 1,
                "column": column_name,
                "type": type_name,
                "nullable": change["nullable"],
            })
            introduced.append((step_id, table_name, type_name))

        elif op == "drop":
            column_name = change["column"]
            if column_name not in columns:
                raise LakePlanError("COLUMN_NOT_FOUND", f"column {table_name}.{column_name} does not exist")
            if len(columns) <= 1:
                raise LakePlanError("COLUMN_CONFLICT", f"cannot drop the last column of table {table_name}")
            del columns[column_name]

            deprecate_id = f"{change_id}:deprecate"
            contract_id = f"{change_id}:contract"
            tasks.append({
                "id": deprecate_id,
                "kind": "deprecate",
                "table": table_name,
                "change": change_id,
                "cost": 1,
                "column": column_name,
            })
            tasks.append({
                "id": contract_id,
                "kind": "contract",
                "table": table_name,
                "change": change_id,
                "cost": 1,
                "column": column_name,
            })
            add_edge(deprecate_id, contract_id, policy["min_compat_window"])

        else:
            old_name = change["from"]
            new_name = change["to"]
            type_name = change["type"]
            if old_name not in columns:
                raise LakePlanError("COLUMN_NOT_FOUND", f"column {table_name}.{old_name} does not exist")
            if new_name in columns:
                raise LakePlanError("COLUMN_CONFLICT", f"column {table_name}.{new_name} already exists")
            del columns[old_name]
            columns[new_name] = type_name

            expand_id = f"{change_id}:expand"
            backfill_id = f"{change_id}:backfill"
            contract_id = f"{change_id}:contract"
            tasks.append({
                "id": expand_id,
                "kind": "expand",
                "table": table_name,
                "change": change_id,
                "cost": 1,
                "from": old_name,
                "to": new_name,
                "type": type_name,
            })
            tasks.append({
                "id": backfill_id,
                "kind": "backfill",
                "table": table_name,
                "change": change_id,
                "cost": 1,
                "from": old_name,
                "to": new_name,
                "type": type_name,
            })
            tasks.append({
                "id": contract_id,
                "kind": "contract",
                "table": table_name,
                "change": change_id,
                "cost": 1,
                "from": old_name,
                "to": new_name,
                "type": type_name,
            })
            add_edge(expand_id, backfill_id, policy["min_compat_window"])
            add_edge(backfill_id, contract_id, policy["min_compat_window"])
            introduced.append((expand_id, table_name, type_name))

    for upgrade in upgrades:
        tasks.append({
            "id": upgrade["id"],
            "kind": "reader_upgrade",
            "table": None,
            "change": None,
            "cost": 1,
            "reader": upgrade["reader"],
            "add_type": upgrade["add_type"],
        })

    task_map = {}
    for task in tasks:
        if task["id"] in task_map:
            raise LakePlanError("INVALID_INPUT", f"duplicate step id: {task['id']}")
        task_map[task["id"]] = task

    for step_id, table_name, type_name in introduced:
        for reader_name in table_map[table_name]["readers"]:
            if type_name in catalog_readers[reader_name]:
                continue
            matching = [
                upgrade
                for upgrade in upgrades
                if upgrade["reader"] == reader_name and upgrade["add_type"] == type_name
            ]
            if not matching:
                raise LakePlanError(
                    "INCOMPATIBLE_READER",
                    f"reader {reader_name} cannot support type {type_name} for table {table_name}",
                )
            add_edge(matching[0]["id"], step_id, 1)

    final_columns = {
        table_name: sorted(columns.keys())
        for table_name, columns in sorted(current.items())
    }
    return tasks, edge_map, final_columns


def _topological_order(task_map, edge_map):
    indegree = {task_id: 0 for task_id in task_map}
    successors = {task_id: [] for task_id in task_map}

    for (pred, succ), lag in edge_map.items():
        if pred not in task_map or succ not in task_map:
            raise LakePlanError("INVALID_INPUT", "step dependency references unknown step")
        if pred == succ:
            raise LakePlanError("INVALID_INPUT", f"self dependency on step {pred}")
        successors[pred].append((succ, lag))
        indegree[succ] += 1

    heap = [task_id for task_id, degree in indegree.items() if degree == 0]
    heapq.heapify(heap)
    order = []

    while heap:
        task_id = heapq.heappop(heap)
        order.append(task_id)
        for succ, _ in successors[task_id]:
            indegree[succ] -= 1
            if indegree[succ] == 0:
                heapq.heappush(heap, succ)

    if len(order) != len(task_map):
        raise LakePlanError("INVALID_INPUT", "step dependency graph contains a cycle")

    return order, successors


def _schedule(tasks, edge_map, version_count, capacity):
    task_map = {task["id"]: task for task in tasks}
    total = len(tasks)
    if total > version_count * capacity:
        raise LakePlanError("INFEASIBLE_PLAN", "total steps exceed total available capacity")

    order, successors = _topological_order(task_map, edge_map)
    predecessors = {task_id: [] for task_id in task_map}
    for (pred, succ), lag in edge_map.items():
        predecessors[succ].append((pred, lag))

    latest = {task_id: version_count - 1 for task_id in task_map}
    for task_id in reversed(order):
        for succ, lag in successors[task_id]:
            candidate = latest[succ] - lag
            if candidate < latest[task_id]:
                latest[task_id] = candidate
        if latest[task_id] < 0:
            raise LakePlanError("INFEASIBLE_PLAN", f"step {task_id} cannot fit before the final version")

    used = [0] * version_count
    assigned = {}

    def dfs(index):
        if index == len(order):
            return True

        task_id = order[index]
        low = 0
        for pred, lag in predecessors[task_id]:
            pred_version = assigned.get(pred)
            if pred_version is None:
                return False
            required = pred_version + lag
            if required > low:
                low = required

        high = latest[task_id]
        if low > high:
            return False

        for version_index in range(low, high + 1):
            if used[version_index] >= capacity:
                continue

            assigned[task_id] = version_index
            used[version_index] += 1

            feasible = True
            for future_index in range(index + 1, len(order)):
                future_task = order[future_index]
                future_low = 0
                for pred, lag in predecessors[future_task]:
                    if pred in assigned:
                        candidate = assigned[pred] + lag
                        if candidate > future_low:
                            future_low = candidate
                if future_low > latest[future_task]:
                    feasible = False
                    break

            if feasible and dfs(index + 1):
                return True

            used[version_index] -= 1
            del assigned[task_id]

        return False

    if not dfs(0):
        raise LakePlanError("INFEASIBLE_PLAN", "no feasible schedule exists under version and capacity constraints")

    return assigned


def build_evolution(catalog, policy):
    tasks, edge_map, final_columns = _prepare(catalog, policy)
    version_count = len(policy["versions"])
    assigned = _schedule(tasks, edge_map, version_count, policy["window_capacity"])

    tasks_by_version = {version: [] for version in policy["versions"]}
    for task in tasks:
        version = policy["versions"][assigned[task["id"]]]
        tasks_by_version[version].append(dict(task))

    version_entries = []
    for version in policy["versions"]:
        steps = sorted(tasks_by_version[version], key=lambda step: step["id"])
        version_entries.append({
            "version": version,
            "steps": steps,
            "used_capacity": len(steps),
            "checkpoint": f"lake-{version}",
        })

    return {
        "versions": version_entries,
        "summary": {
            "total_steps": len(tasks),
            "final_columns": final_columns,
        },
    }


def _invalid_plan(message):
    raise LakePlanError("INVALID_PLAN", message)


def validate_evolution(evolution, catalog, policy):
    try:
        tasks, edge_map, final_columns = _prepare(catalog, policy)
    except LakePlanError as exc:
        _invalid_plan(str(exc))

    task_map = {task["id"]: task for task in tasks}

    if not isinstance(evolution, dict):
        _invalid_plan("evolution must be an object")
    evolution_versions = evolution.get("versions")
    if not isinstance(evolution_versions, list):
        _invalid_plan("evolution.versions must be an array")

    expected_versions = policy["versions"]
    if len(evolution_versions) != len(expected_versions):
        _invalid_plan("evolution must cover every policy version exactly once")

    step_version = {}
    capacity = policy["window_capacity"]

    for version_index, expected_version in enumerate(expected_versions):
        entry = evolution_versions[version_index]
        if not isinstance(entry, dict):
            _invalid_plan(f"version entry {expected_version} must be an object")
        if entry.get("version") != expected_version:
            _invalid_plan(f"version order mismatch at index {version_index}")
        if entry.get("checkpoint") != f"lake-{expected_version}":
            _invalid_plan(f"invalid checkpoint for version {expected_version}")

        steps = entry.get("steps")
        if not isinstance(steps, list):
            _invalid_plan(f"steps for version {expected_version} must be an array")
        used_capacity = entry.get("used_capacity")
        if not isinstance(used_capacity, int) or isinstance(used_capacity, bool):
            _invalid_plan(f"used_capacity for version {expected_version} must be integer")
        if used_capacity != len(steps):
            _invalid_plan(f"used_capacity mismatch for version {expected_version}")
        if used_capacity > capacity:
            _invalid_plan(f"capacity exceeded in version {expected_version}")

        step_ids = []
        for step in steps:
            if not isinstance(step, dict):
                _invalid_plan(f"step in version {expected_version} must be an object")
            for key in ("id", "kind", "table", "change", "cost"):
                if key not in step:
                    _invalid_plan(f"step missing field {key} in version {expected_version}")
            step_id = step.get("id")
            if not isinstance(step_id, str) or not step_id:
                _invalid_plan("step id must be non-empty")
            if step_id in step_version:
                _invalid_plan(f"duplicate step id {step_id}")
            if step_id not in task_map:
                _invalid_plan(f"unexpected step id {step_id}")

            expected_task = task_map[step_id]
            if step.get("kind") != expected_task["kind"]:
                _invalid_plan(f"step {step_id} kind mismatch")
            if step.get("table") != expected_task.get("table"):
                _invalid_plan(f"step {step_id} table mismatch")
            if step.get("change") != expected_task.get("change"):
                _invalid_plan(f"step {step_id} change mismatch")
            if step.get("cost") != 1:
                _invalid_plan(f"step {step_id} cost must be 1")

            if expected_task["kind"] == "reader_upgrade":
                if step.get("reader") != expected_task.get("reader"):
                    _invalid_plan(f"step {step_id} reader mismatch")
                if step.get("add_type") != expected_task.get("add_type"):
                    _invalid_plan(f"step {step_id} add_type mismatch")

            step_ids.append(step_id)
            step_version[step_id] = version_index

        if step_ids != sorted(step_ids):
            _invalid_plan(f"steps in version {expected_version} are not sorted by id")

    expected_ids = set(task_map.keys())
    actual_ids = set(step_version.keys())
    if expected_ids != actual_ids:
        missing = sorted(expected_ids - actual_ids)
        extra = sorted(actual_ids - expected_ids)
        _invalid_plan(f"step set mismatch; missing={missing}, extra={extra}")

    for (pred, succ), lag in edge_map.items():
        pred_index = step_version[pred]
        succ_index = step_version[succ]
        if succ_index < pred_index + lag:
            _invalid_plan(f"step {succ} is too early relative to {pred}; requires version gap {lag}")

    table_states = initial_table_states(catalog)
    reader_types = {
        reader: set(types)
        for reader, types in initial_reader_types(catalog).items()
    }

    for entry in evolution_versions:
        ordered_steps = sorted(entry["steps"], key=lambda step: step["id"])
        reader_steps = [step for step in ordered_steps if step.get("kind") == "reader_upgrade"]
        table_steps = [step for step in ordered_steps if step.get("kind") != "reader_upgrade"]

        for step in reader_steps:
            task = task_map[step["id"]]
            reader_types.setdefault(task["reader"], set()).add(task["add_type"])

        for step in table_steps:
            task = task_map[step["id"]]
            try:
                apply_table_step(task, table_states)
            except LakePlanError as exc:
                _invalid_plan(str(exc))

        try:
            check_compatibility(catalog, table_states, reader_types)
        except LakePlanError as exc:
            _invalid_plan(str(exc))

    summary = evolution.get("summary")
    if not isinstance(summary, dict):
        _invalid_plan("evolution.summary must be an object")
    if summary.get("total_steps") != len(tasks):
        _invalid_plan("summary.total_steps mismatch")

    simulated_final = {
        table_name: sorted(columns.keys())
        for table_name, columns in sorted(table_states.items())
    }
    if simulated_final != final_columns:
        _invalid_plan("simulated final columns differ from policy result")
    if summary.get("final_columns") != final_columns:
        _invalid_plan("summary.final_columns mismatch")

    return True
