import heapq
from collections import deque
from typing import Any, Dict, Iterable, List, Set, Tuple

from .errors import PlannerError
from .versioning import (
    VALID_CHANGES,
    VersionTuple,
    bump_version,
    format_version,
    parse_version,
)


def _is_nonempty_string(value: object) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _invalid_input(message: str) -> None:
    raise PlannerError("INVALID_INPUT", message)


def _get_bool(item: Dict[str, Any], key: str, package_label: str) -> bool:
    value = item.get(key)
    if not isinstance(value, bool):
        _invalid_input(f"package {package_label} field {key} must be a boolean")
    return value


def _validate_and_normalize(spec: object) -> Tuple[str, int, List[Dict[str, Any]]]:
    if not isinstance(spec, dict):
        _invalid_input("spec must be a JSON object")

    train = spec.get("train")
    if not _is_nonempty_string(train):
        _invalid_input("train must be a non-empty string")

    max_parallel = spec.get("max_parallel")
    if (
        isinstance(max_parallel, bool)
        or not isinstance(max_parallel, int)
        or max_parallel < 1
    ):
        _invalid_input("max_parallel must be an integer greater than or equal to 1")

    raw_packages = spec.get("packages")
    if not isinstance(raw_packages, list) or not raw_packages:
        _invalid_input("packages must be a non-empty array")

    seen_names: Set[str] = set()
    packages: List[Dict[str, Any]] = []

    for index, raw_package in enumerate(raw_packages):
        if not isinstance(raw_package, dict):
            _invalid_input(f"packages[{index}] must be an object")

        name = raw_package.get("name")
        if not _is_nonempty_string(name):
            _invalid_input(f"packages[{index}].name must be a non-empty string")

        if name in seen_names:
            raise PlannerError("DUPLICATE_PACKAGE", f"duplicate package name: {name}")
        seen_names.add(name)

        version_text = raw_package.get("version")
        version_tuple = parse_version(version_text, f"packages[{index}].version")

        change = raw_package.get("change")
        if not isinstance(change, str) or change not in VALID_CHANGES:
            _invalid_input(
                f"packages[{index}].change must be one of none, patch, minor, major"
            )

        package_label = f"{name} (index {index})"
        publish = _get_bool(raw_package, "publish", package_label)
        canary = _get_bool(raw_package, "canary", package_label)
        codemod = _get_bool(raw_package, "codemod", package_label)

        owner = raw_package.get("owner")
        if not _is_nonempty_string(owner):
            _invalid_input(f"packages[{index}].owner must be a non-empty string")

        raw_dependencies = raw_package.get("depends_on")
        if not isinstance(raw_dependencies, list):
            _invalid_input(f"packages[{index}].depends_on must be an array")

        dependencies: List[Dict[str, Any]] = []
        for dep_index, raw_dependency in enumerate(raw_dependencies):
            if not isinstance(raw_dependency, dict):
                _invalid_input(
                    f"packages[{index}].depends_on[{dep_index}] must be an object"
                )

            dependency_name = raw_dependency.get("name")
            if not _is_nonempty_string(dependency_name):
                _invalid_input(
                    f"packages[{index}].depends_on[{dep_index}].name must be a non-empty string"
                )

            minimum_text = raw_dependency.get("min_version")
            minimum_tuple = parse_version(
                minimum_text,
                f"packages[{index}].depends_on[{dep_index}].min_version",
            )

            dependencies.append(
                {
                    "name": dependency_name,
                    "min_version_text": minimum_text,
                    "min_version": minimum_tuple,
                }
            )

        if canary and not publish:
            _invalid_input(
                f"package {name} has canary=true but publish=false"
            )

        packages.append(
            {
                "name": name,
                "version_text": version_text,
                "version": version_tuple,
                "change": change,
                "publish": publish,
                "canary": canary,
                "codemod": codemod,
                "owner": owner,
                "dependencies": dependencies,
            }
        )

    return train, max_parallel, packages


def _check_unknown_packages(packages: List[Dict[str, Any]]) -> None:
    known = {package["name"] for package in packages}

    for package in packages:
        for dependency in package["dependencies"]:
            dependency_name = dependency["name"]
            if dependency_name not in known:
                raise PlannerError(
                    "UNKNOWN_PACKAGE",
                    f"package {package['name']} depends on unknown package {dependency_name}",
                )


def _check_dependency_cycles(packages: List[Dict[str, Any]]) -> None:
    indegree: Dict[str, int] = {package["name"]: 0 for package in packages}
    adjacency: Dict[str, List[str]] = {package["name"]: [] for package in packages}

    for package in packages:
        package_name = package["name"]
        for dependency in package["dependencies"]:
            dependency_name = dependency["name"]
            adjacency[package_name].append(dependency_name)
            indegree[dependency_name] += 1

    queue = deque(
        package_name
        for package_name, degree in indegree.items()
        if degree == 0
    )
    processed = 0

    while queue:
        current = queue.popleft()
        processed += 1
        for dependent in adjacency[current]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                queue.append(dependent)

    if processed != len(packages):
        raise PlannerError(
            "DEPENDENCY_CYCLE",
            "package dependency graph contains a cycle",
        )


def _calculate_versions(
    packages: List[Dict[str, Any]],
) -> Dict[str, VersionTuple]:
    new_versions: Dict[str, VersionTuple] = {}
    for package in packages:
        new_versions[package["name"]] = bump_version(
            package["version"], package["change"]
        )
    return new_versions


def _check_constraints(
    packages: List[Dict[str, Any]],
    new_versions: Dict[str, VersionTuple],
) -> None:
    for package in packages:
        for dependency in package["dependencies"]:
            dependency_name = dependency["name"]
            required = dependency["min_version"]
            available = new_versions[dependency_name]

            if available < required:
                raise PlannerError(
                    "UNSATISFIED_CONSTRAINT",
                    (
                        f"package {package['name']} requires {dependency_name}>="
                        f"{format_version(required)}, but its new version is "
                        f"{format_version(available)}"
                    ),
                )


def _ordered_unique(values: Iterable[str]) -> List[str]:
    result: List[str] = []
    seen: Set[str] = set()
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _make_task(
    task_id: str,
    package_name: str,
    kind: str,
    owner: str,
    depends_on: List[str],
    outputs: List[str],
    acceptance: List[str],
) -> Dict[str, Any]:
    return {
        "id": task_id,
        "package": package_name,
        "kind": kind,
        "owner": owner,
        "depends_on": depends_on,
        "outputs": outputs,
        "acceptance": acceptance,
    }


def _build_tasks(
    packages: List[Dict[str, Any]],
    new_versions: Dict[str, VersionTuple],
) -> List[Dict[str, Any]]:
    package_by_name = {package["name"]: package for package in packages}
    tasks: List[Dict[str, Any]] = []

    # This loop order is also the deterministic task construction order.
    for package in packages:
        if package["change"] == "none":
            continue

        name = package["name"]
        owner = package["owner"]
        new_version_text = format_version(new_versions[name])

        prepare_dependencies: List[str] = []
        for dependency in package["dependencies"]:
            dependency_name = dependency["name"]
            dependency_package = package_by_name[dependency_name]

            if dependency_package["change"] == "none":
                continue

            if dependency_package["publish"]:
                prepare_dependencies.append(f"publish:{dependency_name}")
            else:
                prepare_dependencies.append(f"test:{dependency_name}")

        prepare_dependencies = _ordered_unique(prepare_dependencies)

        tasks.append(
            _make_task(
                task_id=f"prepare:{name}",
                package_name=name,
                kind="prepare",
                owner=owner,
                depends_on=prepare_dependencies,
                outputs=[
                    f"{name}@{new_version_text}",
                    f"changelog:{name}@{new_version_text}",
                ],
                acceptance=[
                    f"{name}@{new_version_text} 验收清单与变更记录已更新"
                ],
            )
        )

        has_codemod = package["codemod"]
        if has_codemod:
            tasks.append(
                _make_task(
                    task_id=f"codemod:{name}",
                    package_name=name,
                    kind="codemod",
                    owner=owner,
                    depends_on=[f"prepare:{name}"],
                    outputs=[
                        f"codemod-report:{name}@{new_version_text}",
                        f"static-check:{name}@{new_version_text}",
                    ],
                    acceptance=[
                        f"{name} 旧 API 用法清零并通过静态检查"
                    ],
                )
            )

        test_dependency = (
            f"codemod:{name}" if has_codemod else f"prepare:{name}"
        )
        tasks.append(
            _make_task(
                task_id=f"test:{name}",
                package_name=name,
                kind="test",
                owner=owner,
                depends_on=[test_dependency],
                outputs=[f"test-report:{name}@{new_version_text}"],
                acceptance=[f"{name}@{new_version_text} 自动化测试通过"],
            )
        )

        if package["publish"]:
            if package["canary"]:
                tasks.append(
                    _make_task(
                        task_id=f"canary:{name}",
                        package_name=name,
                        kind="canary",
                        owner=owner,
                        depends_on=[f"test:{name}"],
                        outputs=[
                            f"canary-report:{name}@{new_version_text}"
                        ],
                        acceptance=[
                            f"{name}@{new_version_text} 灰度验证通过"
                        ],
                    )
                )
                publish_dependency = f"canary:{name}"
            else:
                publish_dependency = f"test:{name}"

            tasks.append(
                _make_task(
                    task_id=f"publish:{name}",
                    package_name=name,
                    kind="publish",
                    owner=owner,
                    depends_on=[publish_dependency],
                    outputs=[f"published:{name}@{new_version_text}"],
                    acceptance=[
                        f"{name}@{new_version_text} 发布完成且校验通过"
                    ],
                )
            )

    task_packages = {task["package"] for task in tasks}
    for package in packages:
        if package["change"] != "none" and package["name"] not in task_packages:
            _invalid_input(
                f"changed package {package['name']} produced no tasks"
            )

    task_ids = {task["id"] for task in tasks}
    if len(task_ids) != len(tasks):
        _invalid_input("task ids must be unique")

    for task in tasks:
        if not task["outputs"] or not task["acceptance"]:
            _invalid_input(
                f"task {task['id']} must have non-empty outputs and acceptance"
            )
        for dependency_id in task["depends_on"]:
            if dependency_id not in task_ids:
                _invalid_input(
                    f"task {task['id']} depends on missing task {dependency_id}"
                )

    return tasks


def _build_waves(
    tasks_in_construction_order: List[Dict[str, Any]],
    max_parallel: int,
) -> List[List[str]]:
    assigned: Set[str] = set()
    waves: List[List[str]] = []

    while len(assigned) < len(tasks_in_construction_order):
        wave: List[str] = []
        used_owners: Set[str] = set()

        for task in tasks_in_construction_order:
            if len(wave) >= max_parallel:
                break

            task_id = task["id"]
            if task_id in assigned:
                continue

            if not all(
                dependency_id in assigned
                for dependency_id in task["depends_on"]
            ):
                continue

            owner = task["owner"]
            if owner in used_owners:
                continue

            wave.append(task_id)
            used_owners.add(owner)

        if not wave:
            raise PlannerError(
                "DEPENDENCY_CYCLE",
                "task graph cannot be scheduled into waves",
            )

        waves.append(wave)
        assigned.update(wave)

    return waves


def _build_topological_order(tasks: List[Dict[str, Any]]) -> List[str]:
    task_by_id = {task["id"]: task for task in tasks}
    indegree: Dict[str, int] = {}
    outgoing: Dict[str, List[str]] = {task["id"]: [] for task in tasks}

    for task in tasks:
        task_id = task["id"]
        dependencies = _ordered_unique(task["depends_on"])
        indegree[task_id] = len(dependencies)

        for dependency_id in dependencies:
            if dependency_id not in task_by_id:
                _invalid_input(
                    f"task {task_id} depends on missing task {dependency_id}"
                )
            outgoing[dependency_id].append(task_id)

    ready = [task_id for task_id, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    order: List[str] = []

    while ready:
        current = heapq.heappop(ready)
        order.append(current)

        for dependent in outgoing[current]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(ready, dependent)

    if len(order) != len(tasks):
        raise PlannerError(
            "DEPENDENCY_CYCLE",
            "task dependency graph contains a cycle",
        )

    return order


def build_plan(spec: object) -> Dict[str, Any]:
    train, max_parallel, packages = _validate_and_normalize(spec)

    _check_unknown_packages(packages)
    _check_dependency_cycles(packages)

    new_versions = _calculate_versions(packages)
    _check_constraints(packages, new_versions)

    tasks_construction_order = _build_tasks(packages, new_versions)
    waves = _build_waves(tasks_construction_order, max_parallel)
    topological_order = _build_topological_order(tasks_construction_order)

    package_outputs = []
    for package in sorted(packages, key=lambda item: item["name"]):
        name = package["name"]
        package_outputs.append(
            {
                "name": name,
                "from_version": package["version_text"],
                "to_version": format_version(new_versions[name]),
                "change": package["change"],
                "changed": package["change"] != "none",
            }
        )

    task_outputs = sorted(
        tasks_construction_order,
        key=lambda task: task["id"],
    )

    bump_counts = {
        "major": 0,
        "minor": 0,
        "patch": 0,
        "none": 0,
    }
    changed_package_count = 0

    for package in packages:
        bump_counts[package["change"]] += 1
        if package["change"] != "none":
            changed_package_count += 1

    return {
        "train": train,
        "packages": package_outputs,
        "tasks": task_outputs,
        "waves": waves,
        "topological_order": topological_order,
        "summary": {
            "changed_package_count": changed_package_count,
            "task_count": len(task_outputs),
            "wave_count": len(waves),
            "bump_counts": bump_counts,
        },
    }
