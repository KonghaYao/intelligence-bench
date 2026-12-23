from collections import defaultdict, deque

from .timeutil import parse_utc_datetime


class PlanValidationError(Exception):
    pass


def _fail(message):
    raise PlanValidationError(message)


def _is_nonempty_string(value):
    return isinstance(value, str) and value.strip() != ""


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


_SENSITIVE_EXACT = {
    "secret",
    "secret_value",
    "secret_key",
    "plaintext",
    "api_key",
    "apikey",
    "private_key",
    "access_key",
    "credential_secret",
}


def _is_sensitive_name(name):
    normalized = name.lower().replace("-", "_")
    if "password" in normalized or "passwd" in normalized:
        return True
    if "token" in normalized or "passphrase" in normalized:
        return True
    if normalized in _SENSITIVE_EXACT:
        return True
    if normalized.endswith("_secret"):
        return True
    if normalized.endswith("_password") or normalized.endswith("_token"):
        return True
    if normalized.endswith("_private_key") or normalized.endswith("_api_key"):
        return True
    return False


def _walk_sensitive(node, path="plan"):
    if isinstance(node, dict):
        for key, value in node.items():
            if not isinstance(key, str):
                _fail(f"non-string field name at {path}")
            if _is_sensitive_name(key):
                _fail(f"sensitive field name at {path}.{key}")
            _walk_sensitive(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _walk_sensitive(value, f"{path}[{index}]")


_ALL_PHASES = {
    "prepare",
    "accept",
    "activate",
    "use",
    "verify",
    "revoke",
    "drain",
    "cutover",
    "resume",
}

_CONSUMER_PHASES = {"accept", "use", "drain", "resume"}
_DUAL_MARKERS = {"accept", "activate", "use", "revoke"}
_SINGLE_MARKERS = {"drain", "cutover", "resume"}
_DUAL_ALLOWED = {"prepare", "accept", "activate", "use", "verify", "revoke"}
_SINGLE_ALLOWED = {"prepare", "drain", "cutover", "resume", "verify"}


def _phase_items(tasks, phase):
    return [task for task in tasks if task["phase"] == phase]


def validate_plan(plan):
    try:
        _validate_plan_internal(plan)
        return True, ""
    except PlanValidationError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"malformed plan: {exc}"


def _validate_plan_internal(plan):
    if not isinstance(plan, dict):
        _fail("plan must be an object")

    _walk_sensitive(plan)

    for key in ("campaign", "max_parallel", "tasks", "waves", "windows", "summary"):
        if key not in plan:
            _fail(f"missing top-level field: {key}")

    if not _is_nonempty_string(plan["campaign"]):
        _fail("campaign must be a non-empty string")

    max_parallel = plan["max_parallel"]
    if not _is_int(max_parallel) or max_parallel < 1:
        _fail("max_parallel must be an integer >= 1")

    raw_tasks = plan["tasks"]
    if not isinstance(raw_tasks, list) or len(raw_tasks) == 0:
        _fail("tasks must be a non-empty array")

    task_map = {}
    groups = defaultdict(list)
    task_ids_in_order = []

    required_task_fields = (
        "id",
        "credential",
        "phase",
        "service",
        "owner",
        "depends_on",
        "action",
        "check",
        "rollback",
        "secret_ref",
    )

    for index, task in enumerate(raw_tasks):
        if not isinstance(task, dict):
            _fail(f"task at index {index} must be an object")
        for field in required_task_fields:
            if field not in task:
                _fail(f"task at index {index} missing field: {field}")

        task_id = task["id"]
        if not _is_nonempty_string(task_id):
            _fail(f"task at index {index} has invalid id")
        if task_id in task_map:
            _fail(f"duplicate task id: {task_id}")

        credential_id = task["credential"]
        if not _is_nonempty_string(credential_id):
            _fail(f"task {task_id} has invalid credential")

        phase = task["phase"]
        if phase not in _ALL_PHASES:
            _fail(f"task {task_id} has invalid phase: {phase!r}")

        service = task["service"]
        if service is not None and not isinstance(service, str):
            _fail(f"task {task_id} has invalid service")
        if phase in _CONSUMER_PHASES:
            if not isinstance(service, str) or service.strip() == "":
                _fail(f"consumer task {task_id} must have a non-empty service")
        else:
            if service not in (None, ""):
                _fail(f"non-consumer task {task_id} must have an empty service")

        if not _is_nonempty_string(task["owner"]):
            _fail(f"task {task_id} has invalid owner")

        depends_on = task["depends_on"]
        if not isinstance(depends_on, list):
            _fail(f"task {task_id} depends_on must be an array")
        seen_dependencies = set()
        for dependency in depends_on:
            if not _is_nonempty_string(dependency):
                _fail(f"task {task_id} has invalid dependency")
            if dependency in seen_dependencies:
                _fail(f"task {task_id} has duplicate dependency: {dependency}")
            seen_dependencies.add(dependency)

        for field in ("action", "check", "rollback", "secret_ref"):
            if not _is_nonempty_string(task[field]):
                _fail(f"task {task_id} has invalid {field}")

        expected_secret_ref = f"credential/{credential_id}/version/{phase}"
        if task["secret_ref"] != expected_secret_ref:
            _fail(f"task {task_id} secret_ref must reference only credential and version stage")

        task_map[task_id] = task
        groups[credential_id].append(task)
        task_ids_in_order.append(task_id)

    if task_ids_in_order != sorted(task_ids_in_order):
        _fail("tasks must be sorted by id ascending")

    adjacency = defaultdict(list)
    indegree = {}
    for task_id, task in task_map.items():
        indegree[task_id] = len(task["depends_on"])
        for dependency in task["depends_on"]:
            if dependency not in task_map:
                _fail(f"task {task_id} depends on unknown task: {dependency}")
            adjacency[dependency].append(task_id)

    queue = deque(task_id for task_id, degree in indegree.items() if degree == 0)
    visited_count = 0
    while queue:
        current = queue.popleft()
        visited_count += 1
        for following in adjacency[current]:
            indegree[following] -= 1
            if indegree[following] == 0:
                queue.append(following)
    if visited_count != len(task_map):
        _fail("task dependencies contain a cycle")

    raw_waves = plan["waves"]
    if not isinstance(raw_waves, list) or len(raw_waves) == 0:
        _fail("waves must be a non-empty array")

    wave_position = {}
    for wave_index, wave in enumerate(raw_waves):
        if not isinstance(wave, list) or len(wave) == 0:
            _fail(f"wave {wave_index} must be a non-empty array")
        if len(wave) > max_parallel:
            _fail(f"wave {wave_index} exceeds max_parallel")
        used_services = set()
        for task_id in wave:
            if not isinstance(task_id, str) or task_id not in task_map:
                _fail(f"wave {wave_index} contains unknown task id")
            if task_id in wave_position:
                _fail(f"task appears more than once in waves: {task_id}")
            service = task_map[task_id]["service"]
            if isinstance(service, str) and service:
                if service in used_services:
                    _fail(f"wave {wave_index} repeats service: {service}")
                used_services.add(service)
            wave_position[task_id] = wave_index

    if set(wave_position.keys()) != set(task_map.keys()):
        _fail("waves must contain every task exactly once")

    for task_id, task in task_map.items():
        for dependency in task["depends_on"]:
            if wave_position[dependency] >= wave_position[task_id]:
                _fail(f"dependency {dependency} of {task_id} is not in an earlier wave")

    raw_windows = plan["windows"]
    if not isinstance(raw_windows, dict):
        _fail("windows must be an object")

    windows = {}
    for credential_id, window in raw_windows.items():
        if not _is_nonempty_string(credential_id):
            _fail("window credential id must be a non-empty string")
        if not isinstance(window, dict):
            _fail(f"window for {credential_id} must be an object")
        start = window.get("start")
        end = window.get("end")
        try:
            start_dt = parse_utc_datetime(start)
            end_dt = parse_utc_datetime(end)
        except ValueError as exc:
            _fail(f"window for {credential_id} is invalid: {exc}")
        if not start_dt < end_dt:
            _fail(f"window for {credential_id} must have start before end")
        windows[credential_id] = window

    single_ids = set()
    dual_ids = set()

    for credential_id, credential_tasks in groups.items():
        phases = {task["phase"] for task in credential_tasks}
        has_dual_marker = bool(phases & _DUAL_MARKERS)
        has_single_marker = bool(phases & _SINGLE_MARKERS)

        if has_dual_marker and has_single_marker:
            _fail(f"credential {credential_id} mixes dual-key and single-key phases")

        if has_dual_marker:
            if not phases.issubset(_DUAL_ALLOWED):
                _fail(f"credential {credential_id} has invalid dual-key phases")
            if credential_id in windows:
                _fail(f"dual-key credential {credential_id} must not have a maintenance window")
            dual_ids.add(credential_id)

            prepares = _phase_items(credential_tasks, "prepare")
            accepts = _phase_items(credential_tasks, "accept")
            activates = _phase_items(credential_tasks, "activate")
            uses = _phase_items(credential_tasks, "use")
            verifies = _phase_items(credential_tasks, "verify")
            revokes = _phase_items(credential_tasks, "revoke")

            if len(prepares) != 1 or len(accepts) < 1 or len(activates) != 1:
                _fail(f"dual-key credential {credential_id} has invalid task counts")
            if len(uses) != len(accepts) or len(verifies) != 1 or len(revokes) != 1:
                _fail(f"dual-key credential {credential_id} has invalid task counts")

            prepare_task = prepares[0]
            activate_task = activates[0]
            verify_task = verifies[0]
            revoke_task = revokes[0]

            accept_services = [task["service"] for task in accepts]
            use_services = [task["service"] for task in uses]
            if len(set(accept_services)) != len(accept_services):
                _fail(f"dual-key credential {credential_id} has duplicate accept services")
            if len(set(use_services)) != len(use_services):
                _fail(f"dual-key credential {credential_id} has duplicate use services")
            if set(accept_services) != set(use_services):
                _fail(f"dual-key credential {credential_id} accept and use services differ")

            if prepare_task["depends_on"]:
                _fail(f"prepare task for {credential_id} must have no dependencies")
            for task in accepts:
                if set(task["depends_on"]) != {prepare_task["id"]}:
                    _fail(f"accept task {task['id']} must depend on prepare")
            accept_ids = {task["id"] for task in accepts}
            if set(activate_task["depends_on"]) != accept_ids:
                _fail(f"activate task for {credential_id} must depend on all accepts")
            if not uses:
                _fail(f"dual-key credential {credential_id} has no use tasks")
            for task in uses:
                if set(task["depends_on"]) != {activate_task["id"]}:
                    _fail(f"use task {task['id']} must depend on activate")
            use_ids = {task["id"] for task in uses}
            if set(verify_task["depends_on"]) != use_ids:
                _fail(f"verify task for {credential_id} must depend on all uses")
            if set(revoke_task["depends_on"]) != {verify_task["id"]}:
                _fail(f"revoke task for {credential_id} must depend on verify")

            prepare_position = wave_position[prepare_task["id"]]
            activate_position = wave_position[activate_task["id"]]
            verify_position = wave_position[verify_task["id"]]
            revoke_position = wave_position[revoke_task["id"]]
            for task in accepts:
                if not prepare_position < wave_position[task["id"]] < activate_position:
                    _fail(f"dual-key phase order is invalid for credential {credential_id}")
            for task in uses:
                if not activate_position < wave_position[task["id"]] < verify_position:
                    _fail(f"dual-key phase order is invalid for credential {credential_id}")
            if not verify_position < revoke_position:
                _fail(f"dual-key phase order is invalid for credential {credential_id}")

        elif has_single_marker:
            if not phases.issubset(_SINGLE_ALLOWED):
                _fail(f"credential {credential_id} has invalid single-key phases")
            if credential_id not in windows:
                _fail(f"single-key credential {credential_id} is missing a maintenance window")
            single_ids.add(credential_id)

            window = windows[credential_id]
            for task in credential_tasks:
                if "maintenance_window" not in task:
                    _fail(f"task {task['id']} is missing maintenance_window")
                if task["maintenance_window"] != window:
                    _fail(f"task {task['id']} maintenance_window differs from credential window")

            prepares = _phase_items(credential_tasks, "prepare")
            drains = _phase_items(credential_tasks, "drain")
            cutovers = _phase_items(credential_tasks, "cutover")
            resumes = _phase_items(credential_tasks, "resume")
            verifies = _phase_items(credential_tasks, "verify")

            if len(prepares) != 1 or len(drains) < 1 or len(cutovers) != 1:
                _fail(f"single-key credential {credential_id} has invalid task counts")
            if len(resumes) != len(drains) or len(verifies) != 1:
                _fail(f"single-key credential {credential_id} has invalid task counts")

            prepare_task = prepares[0]
            cutover_task = cutovers[0]
            verify_task = verifies[0]

            drain_services = [task["service"] for task in drains]
            resume_services = [task["service"] for task in resumes]
            if len(set(drain_services)) != len(drain_services):
                _fail(f"single-key credential {credential_id} has duplicate drain services")
            if len(set(resume_services)) != len(resume_services):
                _fail(f"single-key credential {credential_id} has duplicate resume services")
            if set(drain_services) != set(resume_services):
                _fail(f"single-key credential {credential_id} drain and resume services differ")

            if prepare_task["depends_on"]:
                _fail(f"prepare task for {credential_id} must have no dependencies")
            for task in drains:
                if set(task["depends_on"]) != {prepare_task["id"]}:
                    _fail(f"drain task {task['id']} must depend on prepare")
            drain_ids = {task["id"] for task in drains}
            if set(cutover_task["depends_on"]) != drain_ids:
                _fail(f"cutover task for {credential_id} must depend on all drains")
            if not resumes:
                _fail(f"single-key credential {credential_id} has no resume tasks")
            for task in resumes:
                if set(task["depends_on"]) != {cutover_task["id"]}:
                    _fail(f"resume task {task['id']} must depend on cutover")
            resume_ids = {task["id"] for task in resumes}
            if set(verify_task["depends_on"]) != resume_ids:
                _fail(f"verify task for {credential_id} must depend on all resumes")

            prepare_position = wave_position[prepare_task["id"]]
            cutover_position = wave_position[cutover_task["id"]]
            verify_position = wave_position[verify_task["id"]]
            for task in drains:
                if not prepare_position < wave_position[task["id"]] < cutover_position:
                    _fail(f"single-key phase order is invalid for credential {credential_id}")
            for task in resumes:
                if not cutover_position < wave_position[task["id"]] < verify_position:
                    _fail(f"single-key phase order is invalid for credential {credential_id}")

        else:
            _fail(f"credential {credential_id} has no recognizable rotation workflow")

    if set(windows.keys()) != single_ids:
        _fail("windows must correspond exactly to single-key credentials")

    summary = plan["summary"]
    if not isinstance(summary, dict):
        _fail("summary must be an object")
    for field in ("task_count", "credential_count", "wave_count"):
        if not _is_int(summary.get(field)):
            _fail(f"summary.{field} must be an integer")

    if summary["task_count"] != len(raw_tasks):
        _fail("summary.task_count does not match tasks")
    if summary["credential_count"] != len(groups):
        _fail("summary.credential_count does not match tasks")
    if summary["wave_count"] != len(raw_waves):
        _fail("summary.wave_count does not match waves")
