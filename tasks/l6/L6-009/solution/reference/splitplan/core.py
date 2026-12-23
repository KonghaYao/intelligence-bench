import heapq
import json
import os
import sys
import tempfile


CHECK_STRINGS = [
    "group-count-within-limit",
    "groups-scheduled",
    "loc-within-budget",
    "no-reverse-dependencies",
]


class SplitError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message

    def text(self):
        if self.message:
            return f"{self.code}: {self.message}"
        return f"{self.code}:"


def _fail(code, message):
    raise SplitError(code, message)


def _is_pos_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_nonempty_str(value):
    return isinstance(value, str) and value != ""


def load_json_file(path, error_code):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SplitError(error_code, f"{path}: {exc}")


def atomic_write_json(path, obj):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd = None
    temp_path = None
    try:
        fd, temp_path = tempfile.mkstemp(
            prefix=".splitplan-", suffix=".tmp", dir=directory
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            json.dump(obj, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def validate_snapshot(data):
    if not isinstance(data, dict):
        _fail("INVALID_SNAPSHOT", "snapshot root must be an object")

    for key in ("modules", "dependencies", "target_groups", "shared_kernel"):
        if key not in data:
            _fail("INVALID_SNAPSHOT", f"missing snapshot field: {key}")

    modules = data["modules"]
    if not isinstance(modules, list) or not modules:
        _fail("INVALID_SNAPSHOT", "modules must be a non-empty array")

    module_loc = {}
    module_names = []
    for index, item in enumerate(modules):
        if not isinstance(item, dict):
            _fail("INVALID_SNAPSHOT", f"modules[{index}] must be an object")
        for field in ("name", "loc", "owner", "violations"):
            if field not in item:
                _fail("INVALID_SNAPSHOT", f"modules[{index}] missing field: {field}")
        name = item["name"]
        if not _is_nonempty_str(name):
            _fail("INVALID_SNAPSHOT", f"modules[{index}].name is invalid")
        if name in module_loc:
            _fail("INVALID_SNAPSHOT", f"duplicate module name: {name}")
        loc = item["loc"]
        if not _is_pos_int(loc):
            _fail("INVALID_SNAPSHOT", f"module {name} has invalid loc")
        if not isinstance(item["owner"], str):
            _fail("INVALID_SNAPSHOT", f"module {name} has invalid owner")
        violations = item["violations"]
        if not isinstance(violations, list) or not all(
            isinstance(v, str) for v in violations
        ):
            _fail("INVALID_SNAPSHOT", f"module {name} has invalid violations")
        module_loc[name] = loc
        module_names.append(name)

    dependencies_raw = data["dependencies"]
    if not isinstance(dependencies_raw, list):
        _fail("INVALID_SNAPSHOT", "dependencies must be an array")
    dependencies = []
    for index, dep in enumerate(dependencies_raw):
        if not isinstance(dep, list) or len(dep) != 2:
            _fail("INVALID_SNAPSHOT", f"dependencies[{index}] must be a pair")
        source, target = dep
        if not _is_nonempty_str(source) or not _is_nonempty_str(target):
            _fail("INVALID_SNAPSHOT", f"dependencies[{index}] has invalid module name")
        dependencies.append((source, target))

    target_groups_raw = data["target_groups"]
    if not isinstance(target_groups_raw, list) or not target_groups_raw:
        _fail("INVALID_SNAPSHOT", "target_groups must be a non-empty array")

    group_members = {}
    for index, group_item in enumerate(target_groups_raw):
        if not isinstance(group_item, dict):
            _fail("INVALID_SNAPSHOT", f"target_groups[{index}] must be an object")
        if "group" not in group_item or "members" not in group_item:
            _fail("INVALID_SNAPSHOT", f"target_groups[{index}] missing fields")
        group_name = group_item["group"]
        if not _is_nonempty_str(group_name):
            _fail("INVALID_SNAPSHOT", f"target_groups[{index}].group is invalid")
        if group_name in group_members:
            _fail("INVALID_SNAPSHOT", f"duplicate group name: {group_name}")
        members = group_item["members"]
        if not isinstance(members, list) or not members:
            _fail(
                "INVALID_SNAPSHOT",
                f"group {group_name} must have a non-empty members array",
            )
        if not all(_is_nonempty_str(m) for m in members):
            _fail("INVALID_SNAPSHOT", f"group {group_name} has invalid member")
        group_members[group_name] = list(members)

    shared_raw = data["shared_kernel"]
    if not isinstance(shared_raw, list):
        _fail("INVALID_SNAPSHOT", "shared_kernel must be an array")
    if not all(_is_nonempty_str(name) for name in shared_raw):
        _fail("INVALID_SNAPSHOT", "shared_kernel has invalid module name")

    known_modules = set(module_names)
    for source, target in dependencies:
        if source not in known_modules:
            _fail("UNKNOWN_MODULE", f"dependency source not found: {source}")
        if target not in known_modules:
            _fail("UNKNOWN_MODULE", f"dependency target not found: {target}")
    for group_name, members in group_members.items():
        for member in members:
            if member not in known_modules:
                _fail(
                    "UNKNOWN_MODULE",
                    f"group {group_name} references unknown module: {member}",
                )
    for name in shared_raw:
        if name not in known_modules:
            _fail("UNKNOWN_MODULE", f"shared_kernel references unknown module: {name}")

    if len(shared_raw) != len(set(shared_raw)):
        _fail("INVALID_SNAPSHOT", "shared_kernel contains duplicate modules")
    shared_kernel = set(shared_raw)

    seen_member_group = {}
    for group_name, members in group_members.items():
        local_seen = set()
        for member in members:
            if member in local_seen:
                _fail(
                    "INVALID_SNAPSHOT",
                    f"module {member} appears more than once in group {group_name}",
                )
            local_seen.add(member)
            if member in shared_kernel:
                _fail(
                    "INVALID_SNAPSHOT",
                    f"shared-kernel module {member} cannot be in a target group",
                )
            if member in seen_member_group:
                _fail(
                    "INVALID_SNAPSHOT",
                    f"module {member} appears in multiple groups",
                )
            seen_member_group[member] = group_name

    for name in module_names:
        if name not in shared_kernel and name not in seen_member_group:
            _fail(
                "INVALID_SNAPSHOT",
                f"module {name} is not in shared_kernel or any target group",
            )

    return {
        "module_names": module_names,
        "module_loc": module_loc,
        "dependencies": dependencies,
        "groups": group_members,
        "shared_kernel": sorted(shared_kernel),
    }


def load_snapshot(path):
    data = load_json_file(path, "INVALID_SNAPSHOT")
    return validate_snapshot(data)


def validate_policy(data):
    if not isinstance(data, dict):
        _fail("INVALID_POLICY", "policy root must be an object")
    for key in (
        "releases",
        "max_groups_per_release",
        "release_loc_budget",
        "strict_ordering",
    ):
        if key not in data:
            _fail("INVALID_POLICY", f"missing policy field: {key}")

    releases = data["releases"]
    if not isinstance(releases, list) or not releases:
        _fail("INVALID_POLICY", "releases must be a non-empty array")
    if not all(_is_nonempty_str(name) for name in releases):
        _fail("INVALID_POLICY", "releases contains an invalid release name")
    if len(releases) != len(set(releases)):
        _fail("INVALID_POLICY", "releases contains duplicate names")

    max_groups = data["max_groups_per_release"]
    if not _is_pos_int(max_groups):
        _fail("INVALID_POLICY", "max_groups_per_release must be a positive integer")

    budget = data["release_loc_budget"]
    if not _is_pos_int(budget):
        _fail("INVALID_POLICY", "release_loc_budget must be a positive integer")

    strict = data["strict_ordering"]
    if not isinstance(strict, bool):
        _fail("INVALID_POLICY", "strict_ordering must be a boolean")

    return {
        "releases": list(releases),
        "max_groups_per_release": max_groups,
        "release_loc_budget": budget,
        "strict_ordering": strict,
    }


def load_policy(path):
    data = load_json_file(path, "INVALID_POLICY")
    return validate_policy(data)


def module_group_map(snapshot):
    result = {}
    for group_name, members in snapshot["groups"].items():
        for member in members:
            result[member] = group_name
    return result


def build_group_graph(snapshot):
    groups = sorted(snapshot["groups"].keys())
    module_to_group = module_group_map(snapshot)
    preds = {group: set() for group in groups}
    succs = {group: set() for group in groups}
    edges = set()

    for source, target in snapshot["dependencies"]:
        source_group = module_to_group.get(source)
        target_group = module_to_group.get(target)
        if (
            source_group is not None
            and target_group is not None
            and source_group != target_group
        ):
            # source depends on target, so target's group must be split first.
            pred = target_group
            succ = source_group
            edges.add((pred, succ))

    for pred, succ in edges:
        succs[pred].add(succ)
        preds[succ].add(pred)

    return groups, preds, succs, sorted(edges)


def toposort_names(groups, preds, succs, key_fn=None):
    indegree = {group: len(preds[group]) for group in groups}
    heap = []
    for group in groups:
        if indegree[group] == 0:
            key = key_fn(group) if key_fn is not None else group
            heapq.heappush(heap, (key, group))

    order = []
    while heap:
        _, group = heapq.heappop(heap)
        order.append(group)
        for succ in succs[group]:
            indegree[succ] -= 1
            if indegree[succ] == 0:
                key = key_fn(succ) if key_fn is not None else succ
                heapq.heappush(heap, (key, succ))

    if len(order) != len(groups):
        remaining = sorted(group for group in groups if indegree[group] > 0)
        _fail(
            "GROUP_CYCLE",
            "group dependency cycle involving: " + ", ".join(remaining),
        )
    return order


def _schedule_groups(snapshot, policy, group_loc):
    groups, preds, succs, _ = build_group_graph(snapshot)
    release_count = len(policy["releases"])
    max_groups = policy["max_groups_per_release"]
    budget = policy["release_loc_budget"]
    strict = policy["strict_ordering"]
    step = 1 if strict else 0

    plain_topological = toposort_names(groups, preds, succs)

    # Prioritize longer dependency chains and heavier groups for deterministic
    # and generally effective greedy scheduling.
    height = {group: 0 for group in groups}
    for group in reversed(plain_topological):
        best = 0
        for succ in succs[group]:
            candidate = height[succ] + 1
            if candidate > best:
                best = candidate
        height[group] = best

    def priority(group):
        return (-height[group], -group_loc[group], group)

    topo = toposort_names(groups, preds, succs, key_fn=priority)

    strict_depth = {group: 0 for group in groups}
    for group in reversed(topo):
        best = 0
        for succ in succs[group]:
            candidate = strict_depth[succ] + step
            if candidate > best:
                best = candidate
        strict_depth[group] = best

    group_count = len(groups)
    total_loc = sum(group_loc.values())

    if group_count > release_count * max_groups:
        _fail("INFEASIBLE_ROADMAP", "not enough group slots across releases")
    if total_loc > release_count * budget:
        _fail("INFEASIBLE_ROADMAP", "total loc exceeds all release budgets")
    for group in groups:
        if group_loc[group] > budget:
            _fail(
                "INFEASIBLE_ROADMAP",
                f"group {group} exceeds release_loc_budget",
            )
    if max(strict_depth.values(), default=0) + 1 > release_count:
        _fail("INFEASIBLE_ROADMAP", "dependency chain is longer than release count")

    def greedy_attempt():
        assignment = {}
        counts = [0] * release_count
        locs = [0] * release_count

        for group in topo:
            lower = 0
            for pred in preds[group]:
                required = assignment[pred] + step
                if required > lower:
                    lower = required
            upper = release_count - 1 - strict_depth[group]
            chosen = None
            for release_index in range(lower, upper + 1):
                weight = group_loc[group]
                if (
                    counts[release_index] < max_groups
                    and locs[release_index] + weight <= budget
                ):
                    chosen = release_index
                    break
            if chosen is None:
                return None
            assignment[group] = chosen
            counts[chosen] += 1
            locs[chosen] += group_loc[group]

        return assignment

    greedy_result = greedy_attempt()
    if greedy_result is not None:
        return greedy_result

    # Exact deterministic backtracking fallback for cases where the earliest
    # greedy placement blocks a later precedence/resource requirement.
    index_of = {group: index for index, group in enumerate(topo)}
    pred_indices = [[] for _ in topo]
    for index, group in enumerate(topo):
        pred_indices[index] = [index_of[pred] for pred in preds[group]]

    assignment_array = [-1] * group_count
    counts = [0] * release_count
    locs = [0] * release_count

    if group_count + 100 > sys.getrecursionlimit():
        sys.setrecursionlimit(group_count + 500)

    def dfs(index):
        if index == group_count:
            return True

        group = topo[index]
        lower = 0
        for pred_index in pred_indices[index]:
            required = assignment_array[pred_index] + step
            if required > lower:
                lower = required

        upper = release_count - 1 - strict_depth[group]
        weight = group_loc[group]

        for release_index in range(lower, upper + 1):
            if counts[release_index] >= max_groups:
                continue
            if locs[release_index] + weight > budget:
                continue

            assignment_array[index] = release_index
            counts[release_index] += 1
            locs[release_index] += weight

            if dfs(index + 1):
                return True

            locs[release_index] -= weight
            counts[release_index] -= 1
            assignment_array[index] = -1

        return False

    if not dfs(0):
        _fail(
            "INFEASIBLE_ROADMAP",
            "no schedule satisfies ordering, group count, and loc constraints",
        )

    return {topo[index]: assignment_array[index] for index in range(group_count)}


def build_roadmap(snapshot, policy):
    group_loc = {
        group: sum(snapshot["module_loc"][member] for member in members)
        for group, members in snapshot["groups"].items()
    }

    assignment = _schedule_groups(snapshot, policy, group_loc)
    release_output = []

    for release_index, release_name in enumerate(policy["releases"]):
        release_groups = sorted(
            group
            for group, assigned_index in assignment.items()
            if assigned_index == release_index
        )
        release_modules = sorted(
            module
            for group in release_groups
            for module in snapshot["groups"][group]
        )
        release_loc = sum(group_loc[group] for group in release_groups)
        release_output.append(
            {
                "release": release_name,
                "groups": release_groups,
                "modules": release_modules,
                "loc": release_loc,
                "gate": {
                    "checks": list(CHECK_STRINGS),
                    "checkpoint": f"gate-{release_name}",
                },
            }
        )

    return {
        "releases": release_output,
        "remaining_monolith": sorted(snapshot["shared_kernel"]),
        "summary": {
            "total_groups": len(snapshot["groups"]),
            "final_release": policy["releases"][-1],
        },
    }


def validate_roadmap(roadmap, snapshot, policy):
    def fail(message):
        _fail("INVALID_ROADMAP", message)

    if not isinstance(roadmap, dict):
        fail("roadmap root must be an object")
    for key in ("releases", "remaining_monolith", "summary"):
        if key not in roadmap:
            fail(f"missing roadmap field: {key}")

    releases = roadmap["releases"]
    release_names = policy["releases"]
    if not isinstance(releases, list):
        fail("releases must be an array")
    if len(releases) != len(release_names):
        fail("roadmap does not cover the policy releases exactly once")

    all_groups = set(snapshot["groups"].keys())
    seen_groups = set()
    release_index_by_name = {}
    roadmap_by_release = {}
    budget = policy["release_loc_budget"]
    max_groups = policy["max_groups_per_release"]

    for index, release_obj in enumerate(releases):
        expected_release = release_names[index]
        if not isinstance(release_obj, dict):
            fail(f"releases[{index}] must be an object")
        for key in ("release", "groups", "modules", "loc", "gate"):
            if key not in release_obj:
                fail(f"releases[{index}] missing field: {key}")

        release_name = release_obj["release"]
        if release_name != expected_release:
            fail(
                f"release coverage/order mismatch at index {index}: "
                f"expected {expected_release}"
            )
        if release_name in roadmap_by_release:
            fail(f"duplicate release: {release_name}")

        group_list = release_obj["groups"]
        if not isinstance(group_list, list) or not all(
            isinstance(group, str) for group in group_list
        ):
            fail(f"release {release_name} groups must be a string array")
        if len(group_list) != len(set(group_list)):
            fail(f"release {release_name} contains duplicate groups")
        if group_list != sorted(group_list):
            fail(f"release {release_name} groups are not sorted")
        for group in group_list:
            if group not in all_groups:
                fail(f"unknown group in release {release_name}: {group}")
            if group in seen_groups:
                fail(f"group appears in multiple releases: {group}")
            seen_groups.add(group)

        if len(group_list) > max_groups:
            fail(f"release {release_name} exceeds max_groups_per_release")

        module_list = release_obj["modules"]
        if not isinstance(module_list, list) or not all(
            isinstance(module, str) for module in module_list
        ):
            fail(f"release {release_name} modules must be a string array")
        if module_list != sorted(module_list):
            fail(f"release {release_name} modules are not sorted")
        expected_modules = sorted(
            module
            for group in group_list
            for module in snapshot["groups"][group]
        )
        if module_list != expected_modules:
            fail(f"release {release_name} modules do not match its groups")

        loc = release_obj["loc"]
        if not isinstance(loc, int) or isinstance(loc, bool):
            fail(f"release {release_name} loc must be an integer")
        expected_loc = sum(
            snapshot["module_loc"][module] for module in expected_modules
        )
        if loc != expected_loc:
            fail(f"release {release_name} loc does not match its modules")
        if loc > budget:
            fail(f"release {release_name} exceeds release_loc_budget")

        gate = release_obj["gate"]
        if not isinstance(gate, dict):
            fail(f"release {release_name} gate must be an object")
        checks = gate.get("checks")
        if not isinstance(checks, list) or not all(
            isinstance(check, str) for check in checks
        ):
            fail(f"release {release_name} gate checks must be a string array")
        if gate.get("checkpoint") != f"gate-{release_name}":
            fail(f"release {release_name} has an invalid gate checkpoint")

        release_index_by_name[release_name] = index
        roadmap_by_release[release_name] = release_obj

    if seen_groups != all_groups:
        missing = sorted(all_groups - seen_groups)
        fail("not every target group is scheduled exactly once: " + ", ".join(missing))

    groups, preds, succs, edges = build_group_graph(snapshot)
    try:
        toposort_names(groups, preds, succs)
    except SplitError:
        fail("group dependency cycle makes the roadmap infeasible")

    strict = policy["strict_ordering"]
    for pred, succ in edges:
        pred_index = _group_release_index(
            roadmap_by_release, release_names, pred
        )
        succ_index = _group_release_index(
            roadmap_by_release, release_names, succ
        )
        if strict:
            if not pred_index < succ_index:
                fail(
                    f"group ordering violation: {pred} must be strictly before {succ}"
                )
        else:
            if not pred_index <= succ_index:
                fail(f"group ordering violation: {pred} must not be after {succ}")

    remaining = roadmap["remaining_monolith"]
    if not isinstance(remaining, list) or not all(
        isinstance(module, str) for module in remaining
    ):
        fail("remaining_monolith must be a string array")
    if remaining != sorted(snapshot["shared_kernel"]):
        fail("remaining_monolith does not equal the shared kernel")

    summary = roadmap["summary"]
    if not isinstance(summary, dict):
        fail("summary must be an object")
    if summary.get("total_groups") != len(snapshot["groups"]):
        fail("summary.total_groups is invalid")
    if summary.get("final_release") != release_names[-1]:
        fail("summary.final_release is invalid")


def _group_release_index(roadmap_by_release, release_names, group):
    for index, release_name in enumerate(release_names):
        if group in roadmap_by_release[release_name]["groups"]:
            return index
    _fail("INVALID_ROADMAP", f"group not found in roadmap: {group}")


def _normalize_gate(record):
    return {
        "release": record["release"],
        "status": record["status"],
        "groups": list(record["groups"]),
        "checks": list(record["checks"]),
        "checkpoint": record["checkpoint"],
    }


def _load_state(state_path, release_names, roadmap_by_release):
    if not os.path.exists(state_path):
        return [], {}

    data = load_json_file(state_path, "GATE_FAILED")
    if not isinstance(data, dict):
        _fail("GATE_FAILED", "state root must be an object")

    completed = data.get("completed_releases")
    if not isinstance(completed, list) or not all(
        isinstance(name, str) for name in completed
    ):
        _fail("GATE_FAILED", "state.completed_releases must be a string array")
    if len(completed) != len(set(completed)):
        _fail("GATE_FAILED", "state.completed_releases contains duplicates")
    if len(completed) > len(release_names):
        _fail("GATE_FAILED", "state has too many completed releases")
    if completed != release_names[: len(completed)]:
        _fail("GATE_FAILED", "state completed_releases is not a roadmap prefix")

    gates = data.get("gates", {})
    if not isinstance(gates, dict):
        _fail("GATE_FAILED", "state.gates must be an object")

    for release_name in completed:
        record = gates.get(release_name)
        if not isinstance(record, dict):
            _fail("GATE_FAILED", f"state missing gate record for {release_name}")
        if record.get("release") != release_name:
            _fail("GATE_FAILED", f"state gate release mismatch for {release_name}")
        if record.get("status") != "PASSED":
            _fail("GATE_FAILED", f"state gate for {release_name} is not PASSED")
        if record.get("checkpoint") != f"gate-{release_name}":
            _fail("GATE_FAILED", f"state checkpoint mismatch for {release_name}")
        groups = record.get("groups")
        if not isinstance(groups, list) or not all(
            isinstance(group, str) for group in groups
        ):
            _fail("GATE_FAILED", f"state gate groups invalid for {release_name}")
        checks = record.get("checks")
        if not isinstance(checks, list) or not all(
            isinstance(check, str) for check in checks
        ):
            _fail("GATE_FAILED", f"state gate checks invalid for {release_name}")
        expected_groups = roadmap_by_release[release_name]["groups"]
        if groups != expected_groups:
            _fail(
                "GATE_FAILED",
                f"state gate groups no longer match roadmap for {release_name}",
            )

    return list(completed), dict(gates)


def _cumulative_reverse_dependency_check(snapshot, extracted_groups):
    module_to_group = module_group_map(snapshot)
    for source, target in snapshot["dependencies"]:
        source_group = module_to_group.get(source)
        target_group = module_to_group.get(target)
        if (
            source_group in extracted_groups
            and target_group is not None
            and target_group not in extracted_groups
        ):
            return False, (
                f"extracted group {source_group} depends on unsplit group "
                f"{target_group} via {source}->{target}"
            )
    return True, ""


def advance_roadmap(
    roadmap,
    snapshot,
    policy,
    state_path,
    out_path,
    requested_release=None,
):
    release_names = policy["releases"]
    roadmap_by_release = {
        release_obj["release"]: release_obj for release_obj in roadmap["releases"]
    }

    completed, gates = _load_state(state_path, release_names, roadmap_by_release)

    if requested_release is not None:
        if requested_release not in release_names:
            _fail("GATE_FAILED", f"unknown release requested: {requested_release}")
        if requested_release in completed:
            record = _normalize_gate(gates[requested_release])
            atomic_write_json(out_path, record)
            return

    if requested_release is None and os.path.exists(out_path):
        try:
            existing_gate = load_json_file(out_path, "GATE_FAILED")
        except SplitError:
            existing_gate = None
        if isinstance(existing_gate, dict) and existing_gate.get("release") in completed:
            recorded_release = existing_gate["release"]
            record = _normalize_gate(gates[recorded_release])
            try:
                current_gate = load_json_file(out_path, "GATE_FAILED")
            except SplitError:
                current_gate = None
            if current_gate != record:
                atomic_write_json(out_path, record)
            return

    if len(completed) == len(release_names):
        target_release = completed[-1]
        record = _normalize_gate(gates[target_release])
        atomic_write_json(out_path, record)
        return

    next_release = release_names[len(completed)]
    if requested_release is not None and requested_release != next_release:
        _fail(
            "GATE_FAILED",
            f"release {requested_release} is not the next unfinished release "
            f"({next_release})",
        )

    release_obj = roadmap_by_release[next_release]
    release_groups = list(release_obj["groups"])

    if len(release_groups) > policy["max_groups_per_release"]:
        _fail("GATE_FAILED", f"release {next_release} exceeds group capacity")
    if release_obj["loc"] > policy["release_loc_budget"]:
        _fail("GATE_FAILED", f"release {next_release} exceeds loc budget")

    expected_modules = sorted(
        module
        for group in release_groups
        for module in snapshot["groups"][group]
    )
    if release_obj["modules"] != expected_modules:
        _fail(
            "GATE_FAILED",
            f"release {next_release} groups are not extracted with planned modules",
        )

    cumulative = set()
    for release_name in release_names[: len(completed) + 1]:
        cumulative.update(roadmap_by_release[release_name]["groups"])

    reverse_ok, reverse_message = _cumulative_reverse_dependency_check(
        snapshot, cumulative
    )
    if not reverse_ok:
        _fail("GATE_FAILED", reverse_message)

    gate_record = {
        "release": next_release,
        "status": "PASSED",
        "groups": release_groups,
        "checks": list(CHECK_STRINGS),
        "checkpoint": f"gate-{next_release}",
    }

    new_completed = completed + [next_release]
    new_gates = dict(gates)
    new_gates[next_release] = gate_record
    new_state = {
        "completed_releases": new_completed,
        "gates": new_gates,
    }

    atomic_write_json(state_path, new_state)
    atomic_write_json(out_path, gate_record)
