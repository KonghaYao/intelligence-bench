import copy
import json
import os
import subprocess
import sys
import tempfile


def decode_bytes(data):
    if isinstance(data, (bytes, bytearray)):
        return data.decode("utf-8", "replace")
    return "" if data is None else str(data)


def bump_version(version, change):
    a, b, c = (int(x) for x in version.split("."))
    if change == "none":
        return f"{a}.{b}.{c}"
    if change == "patch":
        return f"{a}.{b}.{c + 1}"
    if change == "minor":
        return f"{a}.{b + 1}.0"
    if change == "major":
        return f"{a + 1}.0.0"
    raise ValueError(f"unsupported change: {change}")


def expected_task_count(spec):
    total = 0
    for pkg in spec["packages"]:
        if pkg["change"] == "none":
            continue
        total += 2  # prepare + test
        if pkg["codemod"]:
            total += 1
        if pkg["publish"]:
            total += 1  # publish
            if pkg["canary"]:
                total += 1
    return total


def get_task_map(plan):
    if not isinstance(plan, dict):
        return None, "plan is not an object"
    tasks = plan.get("tasks")
    if not isinstance(tasks, list):
        return None, "tasks is not an array"
    task_map = {}
    for task in tasks:
        if not isinstance(task, dict):
            return None, "task entry is not an object"
        tid = task.get("id")
        if not isinstance(tid, str):
            return None, "task id is not a string"
        if tid in task_map:
            return None, f"duplicate task id: {tid}"
        task_map[tid] = task
    return task_map, ""


def validate_packages(spec, plan):
    errors = []
    if not isinstance(plan, dict):
        return False, "plan is not an object"
    packages = plan.get("packages")
    if not isinstance(packages, list):
        return False, "packages is not an array"

    expected_names = sorted(p["name"] for p in spec["packages"])
    got_names = [
        p.get("name") if isinstance(p, dict) else None
        for p in packages
    ]
    if got_names != expected_names:
        errors.append(
            f"package names/order mismatch: expected={expected_names!r}, got={got_names!r}"
        )

    by_name = {}
    for record in packages:
        if isinstance(record, dict) and isinstance(record.get("name"), str):
            by_name[record["name"]] = record

    for pkg in spec["packages"]:
        name = pkg["name"]
        record = by_name.get(name)
        if record is None:
            errors.append(f"missing package record: {name}")
            continue

        expected_to = bump_version(pkg["version"], pkg["change"])
        expected_changed = pkg["change"] != "none"

        if record.get("from_version") != pkg["version"]:
            errors.append(
                f"{name}: from_version expected {pkg['version']!r}, got {record.get('from_version')!r}"
            )
        if record.get("to_version") != expected_to:
            errors.append(
                f"{name}: to_version expected {expected_to!r}, got {record.get('to_version')!r}"
            )
        if record.get("change") != pkg["change"]:
            errors.append(
                f"{name}: change expected {pkg['change']!r}, got {record.get('change')!r}"
            )
        changed_value = record.get("changed")
        if not isinstance(changed_value, bool) or changed_value != expected_changed:
            errors.append(
                f"{name}: changed expected {expected_changed!r}, got {changed_value!r}"
            )

    return (len(errors) == 0), "; ".join(errors)


def validate_tasks(spec, plan):
    errors = []
    if not isinstance(plan, dict):
        return False, "plan is not an object"

    tasks = plan.get("tasks")
    if not isinstance(tasks, list):
        return False, "tasks is not an array"

    ids = []
    for task in tasks:
        if not isinstance(task, dict):
            errors.append("task entry is not an object")
            continue
        tid = task.get("id")
        if not isinstance(tid, str):
            errors.append("task id is not a string")
        else:
            ids.append(tid)

    if ids != sorted(ids):
        errors.append("tasks are not sorted by id ascending")
    if len(ids) != len(set(ids)):
        errors.append("duplicate task ids found")

    task_map, map_error = get_task_map(plan)
    if task_map is None:
        return False, map_error

    pkg_input = {p["name"]: p for p in spec["packages"]}
    expected_dependencies = {}
    expected_ids = []

    for pkg in spec["packages"]:
        name = pkg["name"]
        if pkg["change"] == "none":
            continue

        prepare_deps = set()
        for dep_edge in pkg.get("depends_on", []):
            dep_name = dep_edge["name"]
            dep_pkg = pkg_input.get(dep_name)
            if dep_pkg is None:
                continue
            if dep_pkg["change"] != "none":
                if dep_pkg["publish"]:
                    prepare_deps.add(f"publish:{dep_name}")
                else:
                    prepare_deps.add(f"test:{dep_name}")

        prepare_id = f"prepare:{name}"
        expected_ids.append(prepare_id)
        expected_dependencies[prepare_id] = prepare_deps

        if pkg["codemod"]:
            codemod_id = f"codemod:{name}"
            expected_ids.append(codemod_id)
            expected_dependencies[codemod_id] = {prepare_id}

        test_id = f"test:{name}"
        expected_ids.append(test_id)
        if pkg["codemod"]:
            expected_dependencies[test_id] = {f"codemod:{name}"}
        else:
            expected_dependencies[test_id] = {prepare_id}

        if pkg["publish"]:
            if pkg["canary"]:
                canary_id = f"canary:{name}"
                expected_ids.append(canary_id)
                expected_dependencies[canary_id] = {test_id}

            publish_id = f"publish:{name}"
            expected_ids.append(publish_id)
            if pkg["canary"]:
                expected_dependencies[publish_id] = {f"canary:{name}"}
            else:
                expected_dependencies[publish_id] = {test_id}

    got_id_set = set(ids)
    expected_id_set = set(expected_ids)
    if got_id_set != expected_id_set:
        missing = sorted(expected_id_set - got_id_set)
        extra = sorted(got_id_set - expected_id_set)
        errors.append(f"task id set mismatch: missing={missing!r}, extra={extra!r}")

    expected_to_versions = {
        p["name"]: bump_version(p["version"], p["change"])
        for p in spec["packages"]
    }

    for tid in expected_ids:
        task = task_map.get(tid)
        if task is None:
            continue

        kind, package_name = tid.split(":", 1)
        pkg = pkg_input.get(package_name)
        if pkg is None:
            errors.append(f"{tid}: package is absent from input")
            continue

        if task.get("kind") != kind:
            errors.append(f"{tid}: kind expected {kind!r}, got {task.get('kind')!r}")
        if task.get("package") != package_name:
            errors.append(
                f"{tid}: package expected {package_name!r}, got {task.get('package')!r}"
            )
        if task.get("owner") != pkg["owner"]:
            errors.append(
                f"{tid}: owner expected {pkg['owner']!r}, got {task.get('owner')!r}"
            )

        deps = task.get("depends_on")
        if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
            errors.append(f"{tid}: depends_on is not an array of strings")
        else:
            if sorted(deps) != sorted(expected_dependencies.get(tid, set())):
                errors.append(
                    f"{tid}: depends_on expected {sorted(expected_dependencies.get(tid, set()))!r}, "
                    f"got {sorted(deps)!r}"
                )

        outputs = task.get("outputs")
        acceptance = task.get("acceptance")
        if not isinstance(outputs, list) or len(outputs) == 0:
            errors.append(f"{tid}: outputs must be a non-empty array")
        if not isinstance(acceptance, list) or len(acceptance) == 0:
            errors.append(f"{tid}: acceptance must be a non-empty array")

        if kind == "prepare" and isinstance(outputs, list):
            token = f"{package_name}@{expected_to_versions[package_name]}"
            if not any(isinstance(x, str) and token in x for x in outputs):
                errors.append(
                    f"{tid}: outputs must contain {token!r}; got {outputs!r}"
                )

    return (len(errors) == 0), "; ".join(errors)


def validate_summary(spec, plan):
    errors = []
    if not isinstance(plan, dict):
        return False, "plan is not an object"
    summary = plan.get("summary")
    if not isinstance(summary, dict):
        return False, "summary is not an object"

    changed_count = sum(1 for p in spec["packages"] if p["change"] != "none")
    task_count = expected_task_count(spec)

    if summary.get("changed_package_count") != changed_count:
        errors.append(
            f"changed_package_count expected {changed_count}, "
            f"got {summary.get('changed_package_count')!r}"
        )
    if summary.get("task_count") != task_count:
        errors.append(
            f"task_count expected {task_count}, got {summary.get('task_count')!r}"
        )

    waves = plan.get("waves")
    if not isinstance(waves, list):
        errors.append("waves is not an array")
    elif summary.get("wave_count") != len(waves):
        errors.append(
            f"wave_count expected {len(waves)}, got {summary.get('wave_count')!r}"
        )

    bump_counts = summary.get("bump_counts")
    if not isinstance(bump_counts, dict):
        errors.append("summary.bump_counts is not an object")
    else:
        counts = {"none": 0, "patch": 0, "minor": 0, "major": 0}
        for pkg in spec["packages"]:
            ch = pkg["change"]
            if ch not in counts:
                errors.append(f"unexpected input change value: {ch!r}")
            else:
                counts[ch] += 1
        for key in ("none", "patch", "minor", "major"):
            if key not in bump_counts:
                errors.append(f"bump_counts missing key {key!r}")
            elif bump_counts.get(key) != counts[key]:
                errors.append(
                    f"bump_counts[{key!r}] expected {counts[key]}, "
                    f"got {bump_counts.get(key)!r}"
                )

    return (len(errors) == 0), "; ".join(errors)


def validate_topological(plan):
    task_map, map_error = get_task_map(plan)
    if task_map is None:
        return False, map_error

    for tid, task in task_map.items():
        deps = task.get("depends_on")
        if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
            return False, f"{tid}: invalid depends_on"

    remaining = set(task_map.keys())
    placed = set()
    expected = []

    while remaining:
        ready = []
        for tid in remaining:
            deps = task_map[tid]["depends_on"]
            if all(dep in placed for dep in deps):
                ready.append(tid)
        if not ready:
            return False, "topological ordering cannot proceed (cycle or unknown dependency)"
        nxt = min(ready)
        expected.append(nxt)
        placed.add(nxt)
        remaining.remove(nxt)

    got = plan.get("topological_order")
    if got != expected:
        return False, f"topological_order mismatch: expected={expected!r}, got={got!r}"
    return True, ""


def validate_waves(spec, plan):
    errors = []
    task_map, map_error = get_task_map(plan)
    if task_map is None:
        return False, map_error

    for tid, task in task_map.items():
        deps = task.get("depends_on")
        if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
            return False, f"{tid}: invalid depends_on"
        if not isinstance(task.get("owner"), str):
            errors.append(f"{tid}: owner is not a string")

    waves = plan.get("waves")
    if not isinstance(waves, list):
        return False, "waves is not an array"

    flat = []
    for wi, wave in enumerate(waves):
        if not isinstance(wave, list):
            errors.append(f"wave {wi} is not an array")
            continue
        if any(not isinstance(tid, str) for tid in wave):
            errors.append(f"wave {wi} contains non-string task id")
            continue
        flat.extend(wave)

    if len(flat) != len(set(flat)):
        errors.append("a task appears more than once in waves")
    if set(flat) != set(task_map.keys()):
        missing = sorted(set(task_map.keys()) - set(flat))
        extra = sorted(set(flat) - set(task_map.keys()))
        errors.append(f"wave task set mismatch: missing={missing!r}, extra={extra!r}")

    max_parallel = spec.get("max_parallel")
    wave_of = {}
    for wi, wave in enumerate(waves):
        if not isinstance(wave, list):
            continue
        if isinstance(max_parallel, int) and len(wave) > max_parallel:
            errors.append(
                f"wave {wi} has {len(wave)} tasks, exceeding max_parallel={max_parallel}"
            )
        owners = set()
        for tid in wave:
            if not isinstance(tid, str):
                continue
            wave_of[tid] = wi
            task = task_map.get(tid)
            if task is not None:
                owner = task.get("owner")
                if isinstance(owner, str):
                    if owner in owners:
                        errors.append(f"wave {wi} repeats owner {owner!r}")
                    owners.add(owner)

    for tid, task in task_map.items():
        if tid not in wave_of:
            continue
        deps = task.get("depends_on", [])
        if not isinstance(deps, list):
            continue
        for dep in deps:
            if dep not in wave_of:
                errors.append(f"{tid}: dependency {dep!r} is absent from waves")
            elif wave_of[dep] >= wave_of[tid]:
                errors.append(
                    f"{tid} in wave {wave_of[tid]} depends on {dep} in wave {wave_of[dep]}"
                )

    construction_order = []
    for pkg in spec["packages"]:
        if pkg["change"] == "none":
            continue
        kinds = ["prepare"]
        if pkg["codemod"]:
            kinds.append("codemod")
        kinds.append("test")
        if pkg["publish"]:
            if pkg["canary"]:
                kinds.append("canary")
            kinds.append("publish")
        for kind in kinds:
            tid = f"{kind}:{pkg['name']}"
            if tid not in task_map:
                errors.append(f"missing task required for wave construction: {tid}")
            else:
                construction_order.append(tid)

    if len(construction_order) != len(task_map):
        errors.append("task set contains tasks outside the specified construction order")

    if isinstance(max_parallel, int) and max_parallel >= 1:
        remaining = set(task_map.keys())
        placed = set()
        expected_waves = []

        while remaining:
            selected = []
            selected_owners = set()
            for tid in construction_order:
                if tid not in remaining:
                    continue
                deps = task_map[tid].get("depends_on", [])
                if not isinstance(deps, list):
                    continue
                if not all(dep in placed for dep in deps):
                    continue
                if len(selected) >= max_parallel:
                    break
                owner = task_map[tid].get("owner")
                owner_key = owner if isinstance(owner, str) else repr(owner)
                if owner_key in selected_owners:
                    continue
                selected.append(tid)
                selected_owners.add(owner_key)
                if len(selected) >= max_parallel:
                    break

            if not selected:
                errors.append("deterministic wave construction became stuck")
                break

            expected_waves.append(selected)
            for tid in selected:
                remaining.remove(tid)
            placed.update(selected)

        if not errors and waves != expected_waves:
            errors.append(
                f"waves mismatch: expected={expected_waves!r}, got={waves!r}"
            )

    return (len(errors) == 0), "; ".join(errors)


def main():
    checks = []
    failures = []

    def add(name, ok, detail=""):
        ok = bool(ok)
        checks.append({"name": name, "pass": ok})
        if not ok:
            failures.append(f"{name}: {detail}" if detail else name)

    if len(sys.argv) != 2:
        add("command_line_argument", False, "usage: python3 check.py <workspace_dir>")
        result = {"pass": False, "checks": checks, "failures": failures}
        print(json.dumps(result, ensure_ascii=False))
        return 1

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        add("workspace_directory", False, f"not a directory: {workspace}")
        result = {"pass": False, "checks": checks, "failures": failures}
        print(json.dumps(result, ensure_ascii=False))
        return 1

    add("workspace_directory", True)

    base_env = os.environ.copy()
    base_env["PYTHONPATH"] = workspace
    base_env["PYTHONDONTWRITEBYTECODE"] = "1"

    def invoke(temp_dir, tag, spec, pre_output=None):
        spec_path = os.path.join(temp_dir, f"{tag}.spec.json")
        out_path = os.path.join(temp_dir, f"{tag}.plan.json")
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump(spec, f, ensure_ascii=False)
        if pre_output is not None:
            with open(out_path, "wb") as f:
                f.write(pre_output)

        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "upgrade_train_planner",
                "plan",
                "--spec",
                spec_path,
                "--out",
                out_path,
            ],
            cwd=workspace,
            env=base_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        return proc.returncode, proc.stdout, proc.stderr, out_path

    base_spec = {
        "train": "platform-2026.07",
        "max_parallel": 2,
        "packages": [
            {
                "name": "core-utils",
                "version": "2.1.0",
                "change": "major",
                "publish": True,
                "canary": False,
                "codemod": True,
                "owner": "core",
                "depends_on": [],
            },
            {
                "name": "orders-api",
                "version": "1.4.0",
                "change": "minor",
                "publish": True,
                "canary": True,
                "codemod": False,
                "owner": "orders",
                "depends_on": [
                    {"name": "core-utils", "min_version": "3.0.0"}
                ],
            },
        ],
    }

    try:
        with tempfile.TemporaryDirectory(prefix="upgrade_train_check_") as temp_dir:
            # Primary acceptance scenario.
            try:
                rc1, stdout1, stderr1, out1 = invoke(temp_dir, "primary_1", base_spec)
                err1 = decode_bytes(stderr1)
                add(
                    "primary_exit_zero",
                    rc1 == 0,
                    f"rc={rc1}, stderr={err1[:500]!r}",
                )

                plan1 = None
                if rc1 == 0 and os.path.isfile(out1):
                    try:
                        with open(out1, "r", encoding="utf-8") as f:
                            plan1 = json.load(f)
                        add("primary_output_json", True)
                    except Exception as exc:
                        add("primary_output_json", False, f"cannot parse output JSON: {exc!r}")
                else:
                    add(
                        "primary_output_json",
                        False,
                        f"exit={rc1}, output_exists={os.path.exists(out1)}",
                    )

                if isinstance(plan1, dict):
                    if plan1.get("train") != base_spec["train"]:
                        add(
                            "primary_train_field",
                            False,
                            f"expected {base_spec['train']!r}, got {plan1.get('train')!r}",
                        )
                    else:
                        add("primary_train_field", True)

                    ok, detail = validate_packages(base_spec, plan1)
                    add("primary_package_versions", ok, detail)

                    ok, detail = validate_tasks(base_spec, plan1)
                    add("primary_tasks_and_dependencies", ok, detail)

                    ok, detail = validate_summary(base_spec, plan1)
                    add("primary_summary", ok, detail)

                    ok, detail = validate_waves(base_spec, plan1)
                    add("primary_waves", ok, detail)

                    ok, detail = validate_topological(plan1)
                    add("primary_topological_order", ok, detail)
                else:
                    for name in (
                        "primary_train_field",
                        "primary_package_versions",
                        "primary_tasks_and_dependencies",
                        "primary_summary",
                        "primary_waves",
                        "primary_topological_order",
                    ):
                        add(name, False, "primary plan unavailable")

                # Repeatability on a second process.
                try:
                    rc2, stdout2, stderr2, out2 = invoke(temp_dir, "primary_2", base_spec)
                    err2 = decode_bytes(stderr2)
                    if (
                        rc2 == 0
                        and os.path.isfile(out1)
                        and os.path.isfile(out2)
                    ):
                        with open(out1, "rb") as f1, open(out2, "rb") as f2:
                            bytes1 = f1.read()
                            bytes2 = f2.read()
                        add(
                            "primary_repeat_byte_identical",
                            bytes1 == bytes2,
                            "two successful runs produced different output bytes",
                        )
                    else:
                        add(
                            "primary_repeat_byte_identical",
                            False,
                            f"rc={rc2}, stderr={err2[:300]!r}, "
                            f"out1={os.path.exists(out1)}, out2={os.path.exists(out2)}",
                        )
                except Exception as exc:
                    add("primary_repeat_byte_identical", False, repr(exc))
            except Exception as exc:
                add("primary_execution", False, repr(exc))

            # Wave scheduling: max_parallel, owner exclusion, construction order,
            # sorting, and lexicographically minimal topological order.
            scheduling_spec = {
                "train": "scheduling-train",
                "max_parallel": 2,
                "packages": [
                    {
                        "name": "zeta",
                        "version": "1.0.0",
                        "change": "patch",
                        "publish": False,
                        "canary": False,
                        "codemod": False,
                        "owner": "team-a",
                        "depends_on": [],
                    },
                    {
                        "name": "alpha",
                        "version": "1.0.0",
                        "change": "patch",
                        "publish": False,
                        "canary": False,
                        "codemod": False,
                        "owner": "team-a",
                        "depends_on": [],
                    },
                    {
                        "name": "beta",
                        "version": "1.0.0",
                        "change": "patch",
                        "publish": False,
                        "canary": False,
                        "codemod": False,
                        "owner": "team-b",
                        "depends_on": [],
                    },
                ],
            }
            try:
                rc, stdout, stderr, out_path = invoke(
                    temp_dir, "scheduling", scheduling_spec
                )
                err = decode_bytes(stderr)
                add(
                    "scheduling_exit_zero",
                    rc == 0,
                    f"rc={rc}, stderr={err[:500]!r}",
                )
                if rc == 0 and os.path.isfile(out_path):
                    try:
                        with open(out_path, "r", encoding="utf-8") as f:
                            sched_plan = json.load(f)
                    except Exception as exc:
                        sched_plan = None
                        add("scheduling_plan_json", False, repr(exc))
                    else:
                        add("scheduling_plan_json", True)

                    if isinstance(sched_plan, dict):
                        ok_p, detail_p = validate_packages(
                            scheduling_spec, sched_plan
                        )
                        ok_t, detail_t = validate_tasks(scheduling_spec, sched_plan)
                        ok_s, detail_s = validate_summary(scheduling_spec, sched_plan)
                        add(
                            "scheduling_packages_tasks_summary",
                            ok_p and ok_t and ok_s,
                            "; ".join(x for x in (detail_p, detail_t, detail_s) if x),
                        )

                        ok_w, detail_w = validate_waves(scheduling_spec, sched_plan)
                        ok_o, detail_o = validate_topological(sched_plan)
                        expected_waves = [
                            ["prepare:zeta", "prepare:beta"],
                            ["test:zeta", "test:beta"],
                            ["prepare:alpha"],
                            ["test:alpha"],
                        ]
                        expected_topo = [
                            "prepare:alpha",
                            "prepare:beta",
                            "prepare:zeta",
                            "test:alpha",
                            "test:beta",
                            "test:zeta",
                        ]
                        extra_errors = []
                        if sched_plan.get("waves") != expected_waves:
                            extra_errors.append(
                                f"explicit waves expected={expected_waves!r}, "
                                f"got={sched_plan.get('waves')!r}"
                            )
                        if sched_plan.get("topological_order") != expected_topo:
                            extra_errors.append(
                                f"explicit topological_order expected={expected_topo!r}, "
                                f"got={sched_plan.get('topological_order')!r}"
                            )
                        add(
                            "scheduling_waves_and_topology",
                            ok_w and ok_o and not extra_errors,
                            "; ".join(
                                x
                                for x in (detail_w, detail_o, *extra_errors)
                                if x
                            ),
                        )
                    else:
                        add(
                            "scheduling_packages_tasks_summary",
                            False,
                            "scheduling plan is not an object",
                        )
                        add(
                            "scheduling_waves_and_topology",
                            False,
                            "scheduling plan is not an object",
                        )
                else:
                    add(
                        "scheduling_plan_json",
                        False,
                        f"exit={rc}, output_exists={os.path.exists(out_path)}",
                    )
                    add(
                        "scheduling_packages_tasks_summary",
                        False,
                        "scheduling plan unavailable",
                    )
                    add(
                        "scheduling_waves_and_topology",
                        False,
                        "scheduling plan unavailable",
                    )
            except Exception as exc:
                add("scheduling_exit_zero", False, repr(exc))

            # Version bump semantics, none packages, publish=false completion
            # dependency, and all bump_counts values.
            semantic_spec = {
                "train": "semantic-train",
                "max_parallel": 3,
                "packages": [
                    {
                        "name": "stable-lib",
                        "version": "1.2.3",
                        "change": "none",
                        "publish": True,
                        "canary": False,
                        "codemod": False,
                        "owner": "stable",
                        "depends_on": [],
                    },
                    {
                        "name": "mini-dep",
                        "version": "2.0.5",
                        "change": "minor",
                        "publish": False,
                        "canary": False,
                        "codemod": False,
                        "owner": "mini",
                        "depends_on": [],
                    },
                    {
                        "name": "patch-util",
                        "version": "1.9.9",
                        "change": "patch",
                        "publish": True,
                        "canary": False,
                        "codemod": False,
                        "owner": "patch",
                        "depends_on": [],
                    },
                    {
                        "name": "mega-app",
                        "version": "1.2.5",
                        "change": "major",
                        "publish": True,
                        "canary": False,
                        "codemod": True,
                        "owner": "mega",
                        "depends_on": [
                            {"name": "stable-lib", "min_version": "1.2.3"},
                            {"name": "mini-dep", "min_version": "2.1.0"},
                            {"name": "patch-util", "min_version": "1.9.10"},
                        ],
                    },
                ],
            }
            try:
                rc, stdout, stderr, out_path = invoke(
                    temp_dir, "semantic", semantic_spec
                )
                err = decode_bytes(stderr)
                add(
                    "semantic_exit_zero",
                    rc == 0,
                    f"rc={rc}, stderr={err[:500]!r}",
                )
                if rc == 0 and os.path.isfile(out_path):
                    try:
                        with open(out_path, "r", encoding="utf-8") as f:
                            semantic_plan = json.load(f)
                    except Exception as exc:
                        semantic_plan = None
                        add("semantic_plan_json", False, repr(exc))
                    else:
                        add("semantic_plan_json", True)

                    if isinstance(semantic_plan, dict):
                        ok_p, detail_p = validate_packages(
                            semantic_spec, semantic_plan
                        )
                        ok_t, detail_t = validate_tasks(
                            semantic_spec, semantic_plan
                        )
                        ok_s, detail_s = validate_summary(
                            semantic_spec, semantic_plan
                        )
                        add(
                            "semantic_versions_tasks_summary",
                            ok_p and ok_t and ok_s,
                            "; ".join(x for x in (detail_p, detail_t, detail_s) if x),
                        )

                        ok_w, detail_w = validate_waves(
                            semantic_spec, semantic_plan
                        )
                        ok_o, detail_o = validate_topological(semantic_plan)
                        add(
                            "semantic_waves_topology",
                            ok_w and ok_o,
                            "; ".join(x for x in (detail_w, detail_o) if x),
                        )
                    else:
                        add(
                            "semantic_versions_tasks_summary",
                            False,
                            "semantic plan is not an object",
                        )
                        add(
                            "semantic_waves_topology",
                            False,
                            "semantic plan is not an object",
                        )
                else:
                    add(
                        "semantic_plan_json",
                        False,
                        f"exit={rc}, output_exists={os.path.exists(out_path)}",
                    )
                    add(
                        "semantic_versions_tasks_summary",
                        False,
                        "semantic plan unavailable",
                    )
                    add(
                        "semantic_waves_topology",
                        False,
                        "semantic plan unavailable",
                    )
            except Exception as exc:
                add("semantic_exit_zero", False, repr(exc))

            # All-none input: valid, zero tasks, no empty publish tasks.
            noop_spec = {
                "train": "noop-train",
                "max_parallel": 2,
                "packages": [
                    {
                        "name": "pkg-a",
                        "version": "1.0.0",
                        "change": "none",
                        "publish": True,
                        "canary": False,
                        "codemod": False,
                        "owner": "a",
                        "depends_on": [],
                    },
                    {
                        "name": "pkg-b",
                        "version": "2.3.4",
                        "change": "none",
                        "publish": False,
                        "canary": False,
                        "codemod": False,
                        "owner": "b",
                        "depends_on": [{"name": "pkg-a", "min_version": "1.0.0"}],
                    },
                ],
            }
            try:
                rc, stdout, stderr, out_path = invoke(temp_dir, "noop", noop_spec)
                err = decode_bytes(stderr)
                ok_exit = rc == 0
                detail_parts = []
                if not ok_exit:
                    detail_parts.append(f"rc={rc}, stderr={err[:300]!r}")
                noop_plan = None
                if ok_exit and os.path.isfile(out_path):
                    try:
                        with open(out_path, "r", encoding="utf-8") as f:
                            noop_plan = json.load(f)
                    except Exception as exc:
                        detail_parts.append(repr(exc))
                elif ok_exit:
                    detail_parts.append("output file missing")

                ok_all = ok_exit and isinstance(noop_plan, dict)
                if ok_all:
                    ok_p, detail_p = validate_packages(noop_spec, noop_plan)
                    ok_t, detail_t = validate_tasks(noop_spec, noop_plan)
                    ok_s, detail_s = validate_summary(noop_spec, noop_plan)
                    ok_w, detail_w = validate_waves(noop_spec, noop_plan)
                    ok_o, detail_o = validate_topological(noop_plan)
                    ok_all = ok_p and ok_t and ok_s and ok_w and ok_o
                    detail_parts.extend(
                        x
                        for x in (detail_p, detail_t, detail_s, detail_w, detail_o)
                        if x
                    )
                add(
                    "all_none_noop_plan",
                    ok_all,
                    "; ".join(detail_parts),
                )
            except Exception as exc:
                add("all_none_noop_plan", False, repr(exc))

            # Failure cases. Every one must exit 2, report the required code
            # on stderr, and not create an output file.
            def run_failure_case(name, spec, code, preexisting=False):
                try:
                    sentinel = b'{"sentinel": true}\n'
                    pre = sentinel if preexisting else None
                    rc, stdout, stderr, out_path = invoke(
                        temp_dir, name, spec, pre_output=pre
                    )
                    err = decode_bytes(stderr)
                    conditions = [rc == 2, f"{code}:" in err]
                    details = [
                        f"rc={rc}",
                        f"stderr={err[:400]!r}",
                    ]
                    if preexisting:
                        exists = os.path.isfile(out_path)
                        unchanged = False
                        if exists:
                            with open(out_path, "rb") as f:
                                unchanged = f.read() == sentinel
                        conditions.append(exists and unchanged)
                        details.append(
                            f"preexisting_output_exists={exists}, unchanged={unchanged}"
                        )
                    else:
                        exists = os.path.exists(out_path)
                        conditions.append(not exists)
                        details.append(f"output_exists={exists}")
                    add(name, all(conditions), ", ".join(details))
                except Exception as exc:
                    add(name, False, repr(exc))

            unsat_spec = copy.deepcopy(base_spec)
            unsat_spec["packages"][1]["depends_on"][0]["min_version"] = "4.0.0"
            run_failure_case(
                "failure_unsatisfied_constraint",
                unsat_spec,
                "UNSATISFIED_CONSTRAINT",
            )

            unknown_spec = copy.deepcopy(base_spec)
            unknown_spec["packages"][1]["depends_on"].append(
                {"name": "ghost-package", "min_version": "1.0.0"}
            )
            run_failure_case(
                "failure_unknown_package",
                unknown_spec,
                "UNKNOWN_PACKAGE",
            )

            canary_without_publish = copy.deepcopy(base_spec)
            canary_without_publish["packages"][1]["publish"] = False
            canary_without_publish["packages"][1]["canary"] = True
            run_failure_case(
                "failure_canary_without_publish",
                canary_without_publish,
                "INVALID_INPUT",
            )

            invalid_version = copy.deepcopy(base_spec)
            invalid_version["packages"][0]["version"] = "1.2"
            run_failure_case(
                "failure_invalid_version",
                invalid_version,
                "INVALID_VERSION",
            )

            cycle_spec = {
                "train": "cycle-train",
                "max_parallel": 2,
                "packages": [
                    {
                        "name": "pkg-a",
                        "version": "1.0.0",
                        "change": "patch",
                        "publish": True,
                        "canary": False,
                        "codemod": False,
                        "owner": "a",
                        "depends_on": [
                            {"name": "pkg-b", "min_version": "1.0.1"}
                        ],
                    },
                    {
                        "name": "pkg-b",
                        "version": "1.0.0",
                        "change": "patch",
                        "publish": True,
                        "canary": False,
                        "codemod": False,
                        "owner": "b",
                        "depends_on": [
                            {"name": "pkg-a", "min_version": "1.0.1"}
                        ],
                    },
                ],
            }
            run_failure_case(
                "failure_dependency_cycle",
                cycle_spec,
                "DEPENDENCY_CYCLE",
            )

            duplicate_spec = copy.deepcopy(base_spec)
            duplicate_spec["packages"].append(
                copy.deepcopy(duplicate_spec["packages"][0])
            )
            run_failure_case(
                "failure_duplicate_package",
                duplicate_spec,
                "DUPLICATE_PACKAGE",
            )

            invalid_min_version = copy.deepcopy(base_spec)
            invalid_min_version["packages"][1]["depends_on"][0][
                "min_version"
            ] = "3.0"
            run_failure_case(
                "failure_invalid_min_version",
                invalid_min_version,
                "INVALID_VERSION",
            )

            empty_train = copy.deepcopy(base_spec)
            empty_train["train"] = ""
            run_failure_case(
                "failure_empty_train",
                empty_train,
                "INVALID_INPUT",
            )

            invalid_parallel = copy.deepcopy(base_spec)
            invalid_parallel["max_parallel"] = 0
            run_failure_case(
                "failure_invalid_max_parallel",
                invalid_parallel,
                "INVALID_INPUT",
            )

            empty_packages = copy.deepcopy(base_spec)
            empty_packages["packages"] = []
            run_failure_case(
                "failure_empty_packages",
                empty_packages,
                "INVALID_INPUT",
            )

            invalid_change = copy.deepcopy(base_spec)
            invalid_change["packages"][0]["change"] = "huge"
            run_failure_case(
                "failure_invalid_change",
                invalid_change,
                "INVALID_INPUT",
            )

            # A failed run must not clobber an already existing output path.
            run_failure_case(
                "failure_preserves_existing_output",
                invalid_version,
                "INVALID_VERSION",
                preexisting=True,
            )
    except Exception as exc:
        add("unexpected_check_error", False, repr(exc))

    result = {
        "pass": len(failures) == 0,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
