from collections import deque
from functools import lru_cache

PENDING = -1
FAIL_NO_FEASIBLE = -2
FAIL_DEPENDENCY = -3


def _id_key(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return (0, value)
    return (1, value)


def _check_id(value, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{name} must be a string or integer")
    if isinstance(value, str) and value == "":
        raise ValueError(f"{name} must not be empty")


def _check_int(value, name: str, minimum=None) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")


def _need(mapping: dict, key: str, where: str):
    if key not in mapping:
        raise ValueError(f"{where}: missing field {key}")
    return mapping[key]


def _validate_inputs(runners: list[dict], jobs: list[dict]) -> None:
    if not isinstance(runners, list):
        raise ValueError("runners must be a list")
    if not isinstance(jobs, list):
        raise ValueError("jobs must be a list")

    runner_ids = set()
    for pos, runner in enumerate(runners):
        where = f"runners[{pos}]"
        if not isinstance(runner, dict):
            raise ValueError(f"{where} must be an object")

        rid = _need(runner, "id", where)
        _check_id(rid, f"{where}.id")
        if rid in runner_ids:
            raise ValueError(f"duplicate runner id: {rid}")
        runner_ids.add(rid)

        for key in ("os", "arch"):
            value = _need(runner, key, where)
            if not isinstance(value, str):
                raise ValueError(f"{where}.{key} must be a string")

        labels = _need(runner, "labels", where)
        if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
            raise ValueError(f"{where}.labels must be a list of strings")

        for key, minimum in (
            ("cpu_slots", 0),
            ("mem_mb", 0),
            ("gpu_count", 0),
            ("max_slots", 0),
            ("shift_minutes", 0),
            ("cost_cents_per_min", 0),
            ("available_at_minute", 0),
        ):
            _check_int(_need(runner, key, where), f"{where}.{key}", minimum)

        online = _need(runner, "online", where)
        if not isinstance(online, bool):
            raise ValueError(f"{where}.online must be a boolean")

    job_ids = set()
    for pos, job in enumerate(jobs):
        where = f"jobs[{pos}]"
        if not isinstance(job, dict):
            raise ValueError(f"{where} must be an object")

        jid = _need(job, "id", where)
        _check_id(jid, f"{where}.id")
        if jid in job_ids:
            raise ValueError(f"duplicate job id: {jid}")
        job_ids.add(jid)

        _check_int(_need(job, "tests", where), f"{where}.tests", 1)
        _check_int(_need(job, "work_minutes", where), f"{where}.work_minutes", 0)
        _check_int(_need(job, "max_shards", where), f"{where}.max_shards", 1)
        _check_int(_need(job, "cpu_slots", where), f"{where}.cpu_slots", 0)
        _check_int(_need(job, "mem_mb", where), f"{where}.mem_mb", 0)

        for key in ("required_labels", "depends_on"):
            value = job.get(key, [])
            if not isinstance(value, list):
                raise ValueError(f"{where}.{key} must be a list")

        if not all(isinstance(x, str) for x in job.get("required_labels", [])):
            raise ValueError(f"{where}.required_labels must contain strings")
        for dep in job.get("depends_on", []):
            _check_id(dep, f"{where}.depends_on item")

        gpu_required = job.get("gpu_required", False)
        if not isinstance(gpu_required, bool):
            raise ValueError(f"{where}.gpu_required must be a boolean")

        for key in ("os", "arch"):
            value = job.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{where}.{key} must be null or a string")

    for pos, job in enumerate(jobs):
        for dep in job.get("depends_on", []):
            if dep not in job_ids:
                raise ValueError(f"jobs[{pos}]: unknown dependency {dep}")


def _find_cycle_blocked(dependencies: list[list[int]]) -> list[bool]:
    n = len(dependencies)
    indices = [-1] * n
    lowlinks = [0] * n
    on_stack = [False] * n
    stack: list[int] = []
    components: list[list[int]] = []
    counter = 0

    def strong_connect(v: int) -> None:
        nonlocal counter
        indices[v] = counter
        lowlinks[v] = counter
        counter += 1
        stack.append(v)
        on_stack[v] = True

        for w in dependencies[v]:
            if indices[w] == -1:
                strong_connect(w)
                lowlinks[v] = min(lowlinks[v], lowlinks[w])
            elif on_stack[w]:
                lowlinks[v] = min(lowlinks[v], indices[w])

        if lowlinks[v] == indices[v]:
            component: list[int] = []
            while True:
                w = stack.pop()
                on_stack[w] = False
                component.append(w)
                if w == v:
                    break
            components.append(component)

    for node in range(n):
        if indices[node] == -1:
            strong_connect(node)

    cycle_nodes = set()
    for component in components:
        if len(component) > 1:
            cycle_nodes.update(component)
        else:
            node = component[0]
            if node in dependencies[node]:
                cycle_nodes.add(node)

    reverse_edges: list[list[int]] = [[] for _ in range(n)]
    for node in range(n):
        for dep in dependencies[node]:
            reverse_edges[dep].append(node)

    blocked = [False] * n
    queue = deque()
    for node in cycle_nodes:
        if not blocked[node]:
            blocked[node] = True
            queue.append(node)

    while queue:
        current = queue.popleft()
        for dependent in reverse_edges[current]:
            if not blocked[dependent]:
                blocked[dependent] = True
                queue.append(dependent)

    return blocked


def plan(runners: list[dict], jobs: list[dict]) -> dict:
    """Create a deterministic, constraint-respecting test dispatch plan."""
    _validate_inputs(runners, jobs)

    original_jobs = list(jobs)
    job_id_to_index = {job["id"]: idx for idx, job in enumerate(original_jobs)}
    dependencies: list[list[int]] = []
    for job in original_jobs:
        dependencies.append([job_id_to_index[dep] for dep in job.get("depends_on", [])])

    blocked_by_cycle = _find_cycle_blocked(dependencies)

    remaining_old_indices = [
        idx for idx in range(len(original_jobs)) if not blocked_by_cycle[idx]
    ]
    old_to_new = {old: new for new, old in enumerate(remaining_old_indices)}

    remaining_jobs = [original_jobs[old] for old in remaining_old_indices]
    remaining_dependencies = [
        [old_to_new[dep] for dep in dependencies[old]] for old in remaining_old_indices
    ]

    sorted_runners = sorted(runners, key=lambda runner: _id_key(runner["id"]))
    runner_count = len(sorted_runners)

    runner_available = [r["available_at_minute"] for r in sorted_runners]
    runner_end_limit = [
        r["available_at_minute"] + r["shift_minutes"] for r in sorted_runners
    ]
    runner_max_slots = [r["max_slots"] for r in sorted_runners]
    runner_rates = [r["cost_cents_per_min"] for r in sorted_runners]
    runner_labels = [set(r["labels"]) for r in sorted_runners]

    static_eligible: list[list[int]] = []
    for job in remaining_jobs:
        required = set(job.get("required_labels", []))
        required_os = job.get("os")
        required_arch = job.get("arch")
        if required_os == "":
            required_os = None
        if required_arch == "":
            required_arch = None
        gpu_required = job.get("gpu_required", False)

        eligible: list[int] = []
        for runner_idx, runner in enumerate(sorted_runners):
            if not runner["online"]:
                continue
            if not required.issubset(runner_labels[runner_idx]):
                continue
            if required_os is not None and runner["os"] != required_os:
                continue
            if required_arch is not None and runner["arch"] != required_arch:
                continue
            if gpu_required and runner["gpu_count"] < 1:
                continue
            if job["cpu_slots"] > runner["cpu_slots"]:
                continue
            if job["mem_mb"] > runner["mem_mb"]:
                continue
            eligible.append(runner_idx)
        static_eligible.append(eligible)

    def make_allocations(job_idx: int, nexts, slots, dependency_end):
        job = remaining_jobs[job_idx]
        candidates = [
            runner_idx
            for runner_idx in static_eligible[job_idx]
            if slots[runner_idx] < runner_max_slots[runner_idx]
            and nexts[runner_idx] < runner_end_limit[runner_idx]
            and (dependency_end is None or nexts[runner_idx] >= dependency_end)
        ]
        if not candidates:
            return []

        total_tests = job["tests"]
        work_minutes = job["work_minutes"]
        max_shards = min(job["max_shards"], total_tests)
        outputs = []
        seen_states = set()

        for shard_count in range(1, max_shards + 1):
            base, extra = divmod(total_tests, shard_count)
            shard_specs = []
            for shard_index in range(shard_count):
                shard_tests = base + 1 if shard_index < extra else base
                duration = max(
                    1,
                    (work_minutes * shard_tests + total_tests - 1) // total_tests,
                )
                shard_specs.append((shard_index, shard_tests, duration))

            grouped = {}
            for shard_index, shard_tests, duration in shard_specs:
                grouped.setdefault(duration, []).append((shard_index, shard_tests))
            groups = sorted(
                grouped.items(), key=lambda item: item[1][0][0]
            )

            local_next = list(nexts)
            local_slots = list(slots)
            records = []

            def finish_assignment() -> None:
                next_tuple = tuple(local_next)
                slot_tuple = tuple(local_slots)
                state_key = (next_tuple, slot_tuple)
                if state_key in seen_states:
                    return
                seen_states.add(state_key)
                used_runners = {record[3] for record in records}
                completion = max(local_next[r] for r in used_runners)
                outputs.append(
                    (next_tuple, slot_tuple, completion, tuple(records))
                )

            def place_group(group_pos: int) -> None:
                if group_pos == len(groups):
                    finish_assignment()
                    return

                duration, entries = groups[group_pos]

                def place_entry(entry_pos: int, min_candidate_pos: int) -> None:
                    if entry_pos == len(entries):
                        place_group(group_pos + 1)
                        return

                    shard_index, shard_tests = entries[entry_pos]
                    for candidate_pos in range(min_candidate_pos, len(candidates)):
                        runner_idx = candidates[candidate_pos]
                        if local_slots[runner_idx] >= runner_max_slots[runner_idx]:
                            continue

                        start = local_next[runner_idx]
                        end = start + duration
                        if end > runner_end_limit[runner_idx]:
                            continue

                        local_next[runner_idx] = end
                        local_slots[runner_idx] += 1
                        records.append(
                            (
                                job["id"],
                                shard_index,
                                shard_count,
                                runner_idx,
                                shard_tests,
                                start,
                                end,
                                duration * runner_rates[runner_idx],
                            )
                        )

                        place_entry(entry_pos + 1, candidate_pos)

                        records.pop()
                        local_slots[runner_idx] -= 1
                        local_next[runner_idx] = start

                place_entry(0, 0)

            place_group(0)

        return outputs

    job_count = len(remaining_jobs)
    initial_statuses = tuple([PENDING] * job_count)
    initial_next = tuple(runner_available)
    initial_slots = tuple([0] * runner_count)

    def normalize(statuses):
        result = list(statuses)
        changed = True
        while changed:
            changed = False
            for job_idx, status in enumerate(result):
                if status != PENDING:
                    continue
                if any(
                    result[dep] in (FAIL_NO_FEASIBLE, FAIL_DEPENDENCY)
                    for dep in remaining_dependencies[job_idx]
                ):
                    result[job_idx] = FAIL_DEPENDENCY
                    changed = True
        return tuple(result)

    def solve(statuses, nexts, slots):
        normalized = normalize(statuses)
        return solve_cached(normalized, nexts, slots)

    @lru_cache(maxsize=None)
    def solve_cached(statuses, nexts, slots):
        pending_indices = [
            idx for idx, status in enumerate(statuses) if status == PENDING
        ]

        if not pending_indices:
            assigned_count = sum(1 for status in statuses if status >= 0)
            total_cost = sum(
                (nexts[idx] - runner_available[idx]) * runner_rates[idx]
                for idx in range(runner_count)
            )
            makespan = 0
            for idx in range(runner_count):
                if slots[idx] > 0 and nexts[idx] > makespan:
                    makespan = nexts[idx]
            score = (-assigned_count, total_cost, makespan)
            return score, (), statuses

        ready = []
        for job_idx in pending_indices:
            if all(
                statuses[dep] >= 0
                for dep in remaining_dependencies[job_idx]
            ):
                ready.append(job_idx)

        if not ready:
            # Remaining graphs are acyclic, so this is only a defensive fallback.
            fallback_job = pending_indices[0]
            changed = list(statuses)
            changed[fallback_job] = FAIL_NO_FEASIBLE
            return solve(tuple(changed), nexts, slots)

        best = None
        any_feasible_allocation = False

        for job_idx in ready:
            deps = remaining_dependencies[job_idx]
            dependency_end = (
                max(statuses[dep] for dep in deps) if deps else None
            )
            allocations = make_allocations(
                job_idx, nexts, slots, dependency_end
            )
            if not allocations:
                continue

            any_feasible_allocation = True
            for new_nexts, new_slots, completion, job_records in allocations:
                new_statuses = list(statuses)
                new_statuses[job_idx] = completion
                child_score, child_records, child_statuses = solve(
                    tuple(new_statuses), new_nexts, new_slots
                )
                candidate = (
                    child_score,
                    job_records + child_records,
                    child_statuses,
                )
                if best is None or candidate[0] < best[0]:
                    best = candidate

        if not any_feasible_allocation:
            for job_idx in ready:
                new_statuses = list(statuses)
                new_statuses[job_idx] = FAIL_NO_FEASIBLE
                child = solve(tuple(new_statuses), nexts, slots)
                candidate = child
                if best is None or candidate[0] < best[0]:
                    best = candidate

        return best

    _, chosen_records, final_statuses = solve(
        initial_statuses, initial_next, initial_slots
    )

    assignments = []
    for (
        job_id,
        shard_index,
        shard_count,
        runner_idx,
        shard_tests,
        start_minute,
        end_minute,
        cost_cents,
    ) in chosen_records:
        assignments.append(
            {
                "job_id": job_id,
                "shard_index": shard_index,
                "shard_count": shard_count,
                "runner_id": sorted_runners[runner_idx]["id"],
                "tests": shard_tests,
                "start_minute": start_minute,
                "end_minute": end_minute,
                "cost_cents": cost_cents,
            }
        )

    assignments.sort(
        key=lambda item: (
            _id_key(item["runner_id"]),
            item["start_minute"],
            _id_key(item["job_id"]),
            item["shard_index"],
        )
    )

    unassigned = []
    for original_idx, job in enumerate(original_jobs):
        if blocked_by_cycle[original_idx]:
            unassigned.append(
                {"job_id": job["id"], "reason": "dependency_cycle"}
            )
            continue

        new_idx = old_to_new[original_idx]
        status = final_statuses[new_idx]
        if status == FAIL_NO_FEASIBLE or status == PENDING:
            unassigned.append(
                {"job_id": job["id"], "reason": "no_feasible_runner"}
            )
        elif status == FAIL_DEPENDENCY:
            unassigned.append(
                {"job_id": job["id"], "reason": "dependency_failed"}
            )

    return {"assignments": assignments, "unassigned": unassigned}
