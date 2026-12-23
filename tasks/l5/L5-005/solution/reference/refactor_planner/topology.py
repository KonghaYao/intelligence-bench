import heapq


class TopologyError(Exception):
    """Raised when a task dependency graph is invalid or cyclic."""


def topological_order(tasks):
    """Return the deterministic lexicographic Kahn topological order."""
    task_ids = [task["id"] for task in tasks]
    id_set = set(task_ids)
    if len(id_set) != len(task_ids):
        raise TopologyError("duplicate task id")

    children = {task_id: [] for task_id in task_ids}
    indegree = {}

    for task in tasks:
        task_id = task["id"]
        dependencies = task.get("depends_on", [])
        if len(set(dependencies)) != len(dependencies):
            raise TopologyError("duplicate dependency on {}".format(task_id))
        for dependency in dependencies:
            if dependency not in id_set:
                raise TopologyError(
                    "unknown dependency {} referenced by {}".format(dependency, task_id)
                )
            if dependency == task_id:
                raise TopologyError("self dependency on {}".format(task_id))
            children[dependency].append(task_id)
        indegree[task_id] = len(dependencies)

    ready = [task_id for task_id in task_ids if indegree[task_id] == 0]
    heapq.heapify(ready)
    order = []

    while ready:
        current = heapq.heappop(ready)
        order.append(current)
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, child)

    if len(order) != len(task_ids):
        raise TopologyError("dependency cycle detected")
    return order


def compute_stages(tasks, order):
    """Group tasks by longest-path dependency level."""
    task_map = {task["id"]: task for task in tasks}
    levels = {}
    for task_id in order:
        dependencies = task_map[task_id].get("depends_on", [])
        if not dependencies:
            levels[task_id] = 0
        else:
            levels[task_id] = 1 + max(levels[dep] for dep in dependencies)

    if not levels:
        return []

    maximum = max(levels.values())
    stages = [[] for _ in range(maximum + 1)]
    for task_id, level in levels.items():
        stages[level].append(task_id)
    for stage in stages:
        stage.sort()
    return stages
