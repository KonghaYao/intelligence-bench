"""Deterministic plugin dependency solver and transactional installer."""

from __future__ import annotations


_INSTALL_OUTCOMES = {"ok", "transient", "checksum_mismatch", "hook_failed"}
_UNINSTALL_OUTCOMES = {"ok", "transient", "not_installed", "permanent"}


def _version_tuple(value):
    parts = str(value).split(".")
    numbers = []
    for part in parts:
        try:
            numbers.append(int(part))
        except (TypeError, ValueError):
            numbers.append(0)
    while numbers and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def _version_satisfies(version, constraint):
    current = _version_tuple(version)
    if not isinstance(constraint, dict):
        return True
    minimum = constraint.get("min")
    if minimum is not None and current < _version_tuple(minimum):
        return False
    maximum = constraint.get("max_exclusive")
    if maximum is not None and current >= _version_tuple(maximum):
        return False
    return True


def _normalise_constraint(value):
    result = {}
    if isinstance(value, dict):
        if value.get("min") is not None:
            result["min"] = value["min"]
        if value.get("max_exclusive") is not None:
            result["max_exclusive"] = value["max_exclusive"]
    return result


def _dependencies(item):
    if not isinstance(item, dict):
        return []
    raw = item.get("depends")
    if not isinstance(raw, dict):
        return []
    return [
        (str(name), _normalise_constraint(constraint))
        for name, constraint in raw.items()
    ]


def _string_list(value):
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if item is not None]


def _provided(item):
    if not isinstance(item, dict):
        return set()
    return set(_string_list(item.get("provides")))


def _conflicts(item):
    if not isinstance(item, dict):
        return set()
    return set(_string_list(item.get("conflicts_with")))


def _has_cycle(selected):
    state = {}

    def visit(name):
        state[name] = 1
        item = selected.get(name, {})
        for dependency, _constraint in _dependencies(item):
            if dependency not in selected:
                continue
            dependency_state = state.get(dependency, 0)
            if dependency_state == 1:
                return True
            if dependency_state == 0 and visit(dependency):
                return True
        state[name] = 2
        return False

    for name in sorted(selected):
        if state.get(name, 0) == 0 and visit(name):
            return True
    return False


def _build_plan(selected):
    levels = {}

    def level(name):
        if name in levels:
            return levels[name]
        deps = [
            dependency
            for dependency, _constraint in _dependencies(selected[name])
            if dependency in selected
        ]
        if not deps:
            value = 0
        else:
            value = 1 + max(level(dependency) for dependency in deps)
        levels[name] = value
        return value

    names = sorted(selected, key=lambda name: (level(name), name))
    return [
        {"name": name, "version": selected[name].get("version")}
        for name in names
    ]


def _solve(request, catalog, excluded):
    request_plugins = request.get("plugins", []) if isinstance(request, dict) else []
    requested_order = []
    requirements = {}

    for entry in request_plugins:
        if not isinstance(entry, dict):
            continue
        raw_name = entry.get("name")
        if raw_name is None:
            continue
        name = str(raw_name)
        if name not in requested_order:
            requested_order.append(name)
        constraint = _normalise_constraint(entry)
        requirements.setdefault(name, []).append(constraint)

    def candidate_compatible(name, item, selected):
        item_conflicts = _conflicts(item)
        if name in item_conflicts:
            return False
        item_provides = _provided(item)
        for other_name, other_item in selected.items():
            if other_name == name:
                continue
            if name in _conflicts(other_item):
                return False
            if other_name in item_conflicts:
                return False
            if item_provides & _provided(other_item):
                return False
        return True

    def search(current_requirements, selected):
        variable = None
        for requested_name in requested_order:
            if requested_name not in selected and requested_name in current_requirements:
                variable = requested_name
                break

        if variable is None:
            remaining = sorted(
                name for name in current_requirements if name not in selected
            )
            if not remaining:
                if _has_cycle(selected):
                    return None
                return selected
            variable = remaining[0]

        available = catalog.get(variable, [])
        if not isinstance(available, list):
            available = []

        candidates = [
            item
            for item in available
            if isinstance(item, dict) and item.get("version") is not None
        ]
        candidates.sort(
            key=lambda item: _version_tuple(item.get("version")), reverse=True
        )

        for item in candidates:
            version = item.get("version")
            if (variable, str(version)) in excluded:
                continue

            constraints = current_requirements.get(variable, [])
            if any(
                not _version_satisfies(version, constraint)
                for constraint in constraints
            ):
                continue

            if not candidate_compatible(variable, item, selected):
                continue

            new_selected = dict(selected)
            new_selected[variable] = item
            new_requirements = {
                name: list(values)
                for name, values in current_requirements.items()
            }

            valid = True
            for dependency, constraint in _dependencies(item):
                new_requirements.setdefault(dependency, []).append(constraint)
                if dependency in new_selected:
                    dependency_version = new_selected[dependency].get("version")
                    if not _version_satisfies(dependency_version, constraint):
                        valid = False
                        break

            if not valid:
                continue

            result = search(new_requirements, new_selected)
            if result is not None:
                return result

        return None

    base_requirements = {
        name: list(constraints) for name, constraints in requirements.items()
    }
    solution = search(base_requirements, {})
    if solution is None:
        return None

    return _build_plan(solution), solution


def _invoke_installer(installer, payload):
    try:
        result = installer(payload)
    except Exception:
        return "transient"
    if isinstance(result, dict):
        status = result.get("status")
        if status in _INSTALL_OUTCOMES:
            return status
    return "transient"


def _invoke_uninstaller(uninstaller, payload):
    try:
        result = uninstaller(payload)
    except Exception:
        return "transient"
    if isinstance(result, dict):
        status = result.get("status")
        if status in _UNINSTALL_OUTCOMES:
            return status
    return "transient"


def _run_plan(
    plan,
    selected_data,
    installer,
    max_attempts,
    attempt_log,
):
    installed_stack = []

    for entry in plan:
        name = entry["name"]
        version = entry["version"]
        package = {"name": name, "version": version}
        item = selected_data.get(name, {})

        raw_mirrors = item.get("mirrors") if isinstance(item, dict) else None
        if raw_mirrors is None:
            mirrors = ["default"]
        elif isinstance(raw_mirrors, (list, tuple)):
            mirrors = [str(mirror) for mirror in raw_mirrors]
            if not mirrors:
                mirrors = ["default"]
        else:
            mirrors = [str(raw_mirrors)]

        package_ok = False
        final_mirror_outcomes = []

        for mirror in mirrors:
            last_outcome = None
            for attempt_number in range(1, max_attempts + 1):
                payload = {
                    "name": name,
                    "version": version,
                    "mirror": mirror,
                    "attempt": attempt_number,
                }
                outcome = _invoke_installer(installer, payload)
                attempt_log.append(
                    {
                        "name": name,
                        "version": version,
                        "mirror": mirror,
                        "attempt": attempt_number,
                        "outcome": outcome,
                    }
                )
                last_outcome = outcome

                if outcome == "ok":
                    installed_stack.append(package)
                    package_ok = True
                    break
                if outcome == "transient":
                    continue
                if outcome == "checksum_mismatch":
                    break
                if outcome == "hook_failed":
                    return False, "hook_failed", package, installed_stack

            final_mirror_outcomes.append(last_outcome or "transient")
            if package_ok:
                break

        if package_ok:
            continue

        if final_mirror_outcomes and all(
            outcome == "checksum_mismatch"
            for outcome in final_mirror_outcomes
        ):
            return False, "checksum_mismatch", package, installed_stack

        if final_mirror_outcomes and all(
            outcome == "transient" for outcome in final_mirror_outcomes
        ):
            return False, "transient", package, installed_stack

        return False, "mixed", package, installed_stack

    return True, None, None, installed_stack


def _rollback(
    target,
    uninstaller,
    max_attempts,
    uninstall_attempt_log,
    rolled_back,
    rollback_failures,
):
    successful_indices = set()
    current_failures = []

    for index in range(len(target) - 1, -1, -1):
        package = target[index]
        name = package["name"]
        version = package["version"]
        success = False
        last_outcome = "transient"

        for attempt_number in range(1, max_attempts + 1):
            payload = {
                "name": name,
                "version": version,
                "attempt": attempt_number,
            }
            outcome = _invoke_uninstaller(uninstaller, payload)
            uninstall_attempt_log.append(
                {
                    "name": name,
                    "version": version,
                    "attempt": attempt_number,
                    "outcome": outcome,
                }
            )
            last_outcome = outcome

            if outcome in ("ok", "not_installed"):
                success = True
                break
            if outcome == "permanent":
                break
            if outcome == "transient":
                continue

        if success:
            successful_indices.add(index)
            rolled_back.append({"name": name, "version": version})
        else:
            failure = {
                "name": name,
                "version": version,
                "outcome": last_outcome,
            }
            rollback_failures.append(failure)
            current_failures.append(failure)

    remaining = [
        {"name": package["name"], "version": package["version"]}
        for index, package in enumerate(target)
        if index not in successful_indices
    ]
    return len(current_failures) == 0, remaining, current_failures


def install_plugins(
    request: dict,
    catalog: dict,
    installer,
    uninstaller,
    max_attempts: int = 2,
) -> dict:
    try:
        attempts_limit = int(max_attempts)
    except (TypeError, ValueError):
        attempts_limit = 2
    if attempts_limit < 1:
        attempts_limit = 1

    attempt_log = []
    uninstall_attempt_log = []
    rolled_back = []
    rollback_failures = []
    replans = []
    repair_tasks = []
    excluded = set()

    active_plan = []
    active_selected = {}
    installed_final = []

    solution = _solve(request, catalog, excluded)
    if solution is None:
        return {
            "status": "conflict_unresolved",
            "selected": {},
            "plan": [],
            "attempts": attempt_log,
            "uninstall_attempts": uninstall_attempt_log,
            "installed": [],
            "rolled_back": rolled_back,
            "rollback_failures": rollback_failures,
            "replans": replans,
            "repair_tasks": repair_tasks,
        }

    active_plan, active_selected = solution
    status = "failed"

    while True:
        success, cause, failed_package, installed_stack = _run_plan(
            active_plan,
            active_selected,
            installer,
            attempts_limit,
            attempt_log,
        )

        if success:
            installed_final = list(installed_stack)
            status = "installed"
            break

        rollback_target = list(installed_stack)
        if cause == "hook_failed" and failed_package is not None:
            rollback_target.append(failed_package)

        rollback_clean, remaining, current_failures = _rollback(
            rollback_target,
            uninstaller,
            attempts_limit,
            uninstall_attempt_log,
            rolled_back,
            rollback_failures,
        )

        if not rollback_clean:
            installed_final = remaining
            for failure in current_failures:
                repair_tasks.append(
                    {
                        "action": "uninstall",
                        "name": failure["name"],
                        "version": failure["version"],
                        "reason": failure["outcome"],
                    }
                )
            status = "rollback_incomplete"
            break

        installed_final = []

        bad_package = cause in ("checksum_mismatch", "hook_failed")
        if bad_package and len(replans) < 1 and failed_package is not None:
            rejected = {
                "name": failed_package["name"],
                "version": failed_package["version"],
            }
            replans.append({"rejected": rejected, "reason": cause})
            excluded.add(
                (failed_package["name"], str(failed_package["version"]))
            )

            replacement = _solve(request, catalog, excluded)
            if replacement is None:
                active_plan = []
                active_selected = {}
                status = "failed"
                break

            active_plan, active_selected = replacement
            continue

        status = "failed"
        break

    selected = {}
    for entry in active_plan:
        selected[entry["name"]] = entry["version"]

    plan_report = [
        {"name": entry["name"], "version": entry["version"]}
        for entry in active_plan
    ]

    return {
        "status": status,
        "selected": selected,
        "plan": plan_report,
        "attempts": attempt_log,
        "uninstall_attempts": uninstall_attempt_log,
        "installed": installed_final,
        "rolled_back": rolled_back,
        "rollback_failures": rollback_failures,
        "replans": replans,
        "repair_tasks": repair_tasks,
    }


__all__ = ["install_plugins"]
