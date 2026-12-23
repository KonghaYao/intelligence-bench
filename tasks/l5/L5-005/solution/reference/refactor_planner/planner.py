from .topology import compute_stages, topological_order


def _strong_components(movable, imports_by_id):
    movable_set = set(movable)
    adjacency = {}
    for module_id in movable:
        adjacency[module_id] = sorted(
            {value for value in imports_by_id[module_id] if value in movable_set}
        )

    reverse = {module_id: [] for module_id in movable}
    for module_id in movable:
        for imported in adjacency[module_id]:
            reverse[imported].append(module_id)
    for module_id in reverse:
        reverse[module_id].sort()

    visited = set()
    finish_order = []
    for start in movable:
        if start in visited:
            continue
        visited.add(start)
        stack = [(start, 0)]
        while stack:
            node, edge_index = stack[-1]
            if edge_index < len(adjacency[node]):
                neighbor = adjacency[node][edge_index]
                stack[-1] = (node, edge_index + 1)
                if neighbor not in visited:
                    visited.add(neighbor)
                    stack.append((neighbor, 0))
            else:
                stack.pop()
                finish_order.append(node)

    visited.clear()
    components = []
    for start in reversed(finish_order):
        if start in visited:
            continue
        visited.add(start)
        stack = [start]
        members = []
        while stack:
            node = stack.pop()
            members.append(node)
            for neighbor in reverse[node]:
                if neighbor not in visited:
                    visited.add(neighbor)
                    stack.append(neighbor)
        components.append(sorted(members))

    components.sort(key=lambda members: min(members))
    return components


def _component_owner(modules, members):
    owners = {modules[module_id]["owner"] for module_id in members}
    if len(owners) == 1:
        return next(iter(owners))
    return "architecture-team"


def _make_task(
    task_id,
    kind,
    owner,
    modules_for_task,
    depends_on,
    moves,
    acceptance,
    rollback,
):
    return {
        "id": task_id,
        "kind": kind,
        "owner": owner,
        "modules": list(modules_for_task),
        "depends_on": sorted(set(depends_on)),
        "moves": moves,
        "acceptance": acceptance,
        "rollback": rollback,
    }


def build_plan(graph):
    project = graph["project"]
    modules = graph["modules"]
    movable = sorted(graph["movable"])
    movable_set = set(movable)

    imports_by_id = {
        module_id: modules[module_id]["imports"] for module_id in modules
    }
    raw_components = _strong_components(movable, imports_by_id)

    components = []
    component_of = {}
    for members in raw_components:
        component_id = min(members)
        cyclic = len(members) > 1 or component_id in set(imports_by_id[component_id])
        if len(members) == 1:
            sole = members[0]
            cyclic = sole in set(imports_by_id[sole])
        component = {
            "component_id": component_id,
            "modules": sorted(members),
            "cyclic": bool(cyclic),
        }
        components.append(component)
        for module_id in members:
            component_of[module_id] = component_id

    components.sort(key=lambda item: item["component_id"])

    upstream_components = {}
    for component in components:
        component_id = component["component_id"]
        dependencies = set()
        for module_id in component["modules"]:
            for imported in imports_by_id[module_id]:
                if imported in movable_set:
                    upstream = component_of[imported]
                    if upstream != component_id:
                        dependencies.add(upstream)
        upstream_components[component_id] = sorted(dependencies)

    repoint_dependencies = {}
    for module_id in sorted(set(modules) - movable_set):
        dependencies = set()
        for imported in imports_by_id[module_id]:
            if imported in movable_set:
                dependencies.add(component_of[imported])
        if dependencies:
            repoint_dependencies[module_id] = sorted(dependencies)

    tasks = []
    for component in components:
        component_id = component["component_id"]
        members = component["modules"]
        owner = _component_owner(modules, members)

        move_id = "move:{}".format(component_id)
        compat_id = "compat:{}".format(component_id)
        verify_id = "verify:{}".format(component_id)

        move_dependencies = [
            "compat:{}".format(value)
            for value in upstream_components[component_id]
        ]
        move_from = list(members)
        move_to = [modules[module_id]["move_to"] for module_id in members]

        tasks.append(
            _make_task(
                move_id,
                "move",
                owner,
                members,
                move_dependencies,
                {"from": move_from, "to": move_to},
                "Component {} is moved atomically and all new module paths import cleanly.".format(
                    component_id
                ),
                "Restore component {} members to their original paths and imports.".format(
                    component_id
                ),
            )
        )

        tasks.append(
            _make_task(
                compat_id,
                "compat",
                owner,
                members,
                [move_id],
                [],
                "Old module paths for component {} remain available through compatibility re-exports.".format(
                    component_id
                ),
                "Remove the compatibility re-export layer for component {}.".format(
                    component_id
                ),
            )
        )

        tasks.append(
            _make_task(
                verify_id,
                "verify",
                owner,
                members,
                [compat_id],
                [],
                "New paths import, old paths remain compatible, and related pytest passes for component {}.".format(
                    component_id
                ),
                "Revert the verified move and compatibility changes for component {}.".format(
                    component_id
                ),
            )
        )

    for module_id in sorted(repoint_dependencies):
        dependencies = [
            "compat:{}".format(component_id)
            for component_id in repoint_dependencies[module_id]
        ]
        tasks.append(
            _make_task(
                "repoint:{}".format(module_id),
                "repoint",
                modules[module_id]["owner"],
                [module_id],
                dependencies,
                [],
                "Caller {} uses the new paths and related pytest passes.".format(module_id),
                "Restore caller {} to its original imports.".format(module_id),
            )
        )

    verify_ids = ["verify:{}".format(component["component_id"]) for component in components]
    repoint_ids = ["repoint:{}".format(module_id) for module_id in sorted(repoint_dependencies)]
    cleanup_dependencies = verify_ids + repoint_ids

    tasks.append(
        _make_task(
            "cleanup-shims",
            "cleanup",
            "architecture-team",
            movable,
            cleanup_dependencies,
            [],
            "All compatibility shims are removed after every verify and repoint task succeeds.",
            "Restore all compatibility shims and rerun verification before cleanup again.",
        )
    )

    tasks.sort(key=lambda task: task["id"])

    order = topological_order(tasks)
    stages = compute_stages(tasks, order)
    max_parallelism = max(len(stage) for stage in stages) if stages else 0

    return {
        "project": project,
        "components": components,
        "tasks": tasks,
        "stages": stages,
        "topological_order": order,
        "summary": {
            "module_count": len(modules),
            "component_count": len(components),
            "cyclic_component_count": sum(
                1 for component in components if component["cyclic"]
            ),
            "task_count": len(tasks),
            "max_parallelism": max_parallelism,
        },
    }
