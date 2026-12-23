import sys
import os
import json
import copy
import tempfile
import subprocess

CANON_CHECKS = ["unit", "integration", "security", "docs"]
CHECKS = []
FAILURES = []


def add_check(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        text = str(detail).replace("\n", " ").replace("\r", " ")
        if len(text) > 500:
            text = text[:500] + "..."
        FAILURES.append(name + (": " + text if text else ""))


def decode_bytes(data):
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    return data.decode("utf-8", errors="replace")


def run_cli(workspace, args, timeout=30):
    cmd = [sys.executable, "-m", "delivery_planner"] + list(args)
    env = os.environ.copy()
    env["PYTHONPATH"] = workspace
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        return subprocess.run(
            cmd,
            cwd=workspace,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        return subprocess.CompletedProcess(
            cmd, -99, b"", ("RUNNER_ERROR: " + repr(exc)).encode("utf-8")
        )


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def read_json_file(path):
    if not os.path.exists(path):
        return None, None, "output file does not exist"
    try:
        with open(path, "rb") as f:
            raw = f.read()
        data = json.loads(raw.decode("utf-8"))
        return raw, data, ""
    except Exception as exc:
        return None, None, repr(exc)


def base_spec():
    return {
        "project": "points",
        "deadline_day": 4,
        "teams": [
            {"name": "backend", "capacity_per_day": 8},
            {"name": "frontend", "capacity_per_day": 8},
        ],
        "items": [
            {
                "name": "api",
                "team": "backend",
                "estimate_hours": 10,
                "depends_on": [],
                "required_checks": ["unit", "integration"],
            },
            {
                "name": "ui",
                "team": "frontend",
                "estimate_hours": 6,
                "depends_on": ["api"],
                "required_checks": ["unit"],
            },
        ],
    }


def derive_expected_tasks(spec):
    tasks = {}
    all_ids = {}

    for item in spec["items"]:
        name = item["name"]
        h = item["estimate_hours"]
        impl_hours = (3 * h + 4) // 5
        remainder = h - impl_hours
        requested = set(item["required_checks"])
        checks = [c for c in CANON_CHECKS if c in requested]
        k = len(checks)

        impl_id = "impl:" + name
        check_ids = ["check:" + name + ":" + c for c in checks]
        all_ids[name] = [impl_id] + check_ids

        tasks[impl_id] = {
            "id": impl_id,
            "item": name,
            "kind": "impl",
            "team": item["team"],
            "hours": impl_hours,
            "depends_on": [],
        }

        if k > 0:
            q, rem = divmod(remainder, k)
            for idx, kind in enumerate(checks):
                check_id = "check:" + name + ":" + kind
                hours = q + (1 if idx < rem else 0)
                tasks[check_id] = {
                    "id": check_id,
                    "item": name,
                    "kind": "check",
                    "team": item["team"],
                    "hours": hours,
                    "depends_on": [impl_id],
                }

    for item in spec["items"]:
        name = item["name"]
        impl_id = "impl:" + name
        deps = []
        for dep in item["depends_on"]:
            deps.extend(all_ids.get(dep, []))
        tasks[impl_id]["depends_on"] = deps

    return tasks


def compute_critical_path(actual_map):
    adj = {}
    for tid, task in actual_map.items():
        if not isinstance(task, dict):
            return None
        deps = task.get("depends_on")
        hours = task.get("hours")
        if not isinstance(deps, list) or type(hours) is not int:
            return None
        for dep in deps:
            if dep not in actual_map:
                return None
        adj[tid] = []

    for tid, task in actual_map.items():
        for dep in task["depends_on"]:
            adj[dep].append(tid)

    sources = []
    for tid, task in actual_map.items():
        if len(task["depends_on"]) == 0:
            sources.append(tid)

    best_weight = None
    best_path = None
    cycle_found = False

    def dfs(node, path, weight):
        nonlocal best_weight, best_path, cycle_found
        if cycle_found:
            return
        if node in path:
            cycle_found = True
            return
        current_weight = weight + actual_map[node]["hours"]
        new_path = path + [node]
        if not adj[node]:
            if (
                best_weight is None
                or current_weight > best_weight
                or (
                    current_weight == best_weight
                    and tuple(new_path) < tuple(best_path)
                )
            ):
                best_weight = current_weight
                best_path = new_path
            return
        for nxt in adj[node]:
            dfs(nxt, new_path, current_weight)

    for source in sources:
        dfs(source, [], 0)
        if cycle_found:
            break

    if cycle_found or best_path is None:
        return None
    return best_path, best_weight


def actual_task_map(data):
    result = {}
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if isinstance(tasks, list):
        for task in tasks:
            if isinstance(task, dict) and isinstance(task.get("id"), str):
                result[task["id"]] = task
    return result


def validate_plan(prefix, spec, data):
    if not isinstance(data, dict):
        add_check(prefix + ".json_object", False, "top-level JSON value is not object")
        return

    required_top = [
        "project",
        "deadline_day",
        "tasks",
        "critical_path",
        "critical_path_hours",
        "project_finish_day",
        "feasible",
        "violations",
        "summary",
    ]
    add_check(
        prefix + ".top_level_fields",
        all(k in data for k in required_top),
        "missing: " + repr([k for k in required_top if k not in data]),
    )
    add_check(
        prefix + ".project_and_deadline",
        data.get("project") == spec["project"]
        and data.get("deadline_day") == spec["deadline_day"],
        "project/deadline mismatch",
    )

    expected_map = derive_expected_tasks(spec)
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        add_check(prefix + ".tasks_is_list", False, "tasks is not a list")
        return

    ids = []
    all_dict_ids = True
    for task in tasks:
        if isinstance(task, dict) and isinstance(task.get("id"), str):
            ids.append(task["id"])
        else:
            all_dict_ids = False
            ids.append(None)

    add_check(
        prefix + ".tasks_sorted_and_unique",
        all_dict_ids
        and len(ids) == len(set(ids))
        and ids == sorted(ids),
        "ids=" + repr(ids),
    )

    actual_map = {}
    for task in tasks:
        if isinstance(task, dict) and isinstance(task.get("id"), str):
            actual_map[task["id"]] = task

    add_check(
        prefix + ".task_id_set",
        all_dict_ids and set(ids) == set(expected_map.keys()),
        "missing="
        + repr(sorted(set(expected_map.keys()) - set(i for i in ids if i)))
        + " extra="
        + repr(sorted(set(i for i in ids if i) - set(expected_map.keys()))),
    )

    field_issues = []
    for tid, expected in expected_map.items():
        task = actual_map.get(tid)
        if not isinstance(task, dict):
            field_issues.append("missing task " + tid)
            continue
        for key in ["item", "kind", "team", "hours"]:
            if task.get(key) != expected[key]:
                field_issues.append(
                    tid
                    + "."
                    + key
                    + " expected "
                    + repr(expected[key])
                    + " got "
                    + repr(task.get(key))
                )
        if type(task.get("hours")) is not int:
            field_issues.append(tid + ".hours is not int")
        deps = task.get("depends_on")
        if (
            not isinstance(deps, list)
            or any(not isinstance(d, str) for d in deps)
            or len(deps) != len(set(deps))
            or set(deps) != set(expected["depends_on"])
        ):
            field_issues.append(
                tid
                + ".depends_on expected "
                + repr(sorted(expected["depends_on"]))
                + " got "
                + repr(deps)
            )

    add_check(
        prefix + ".task_fields_and_dependencies",
        not field_issues,
        "; ".join(field_issues[:5]),
    )

    item_sums = {}
    for item in spec["items"]:
        item_sums[item["name"]] = 0
    for task in actual_map.values():
        item_name = task.get("item")
        hours = task.get("hours")
        if item_name in item_sums and type(hours) is int:
            item_sums[item_name] += hours

    sum_issues = []
    for item in spec["items"]:
        if item_sums.get(item["name"]) != item["estimate_hours"]:
            sum_issues.append(
                item["name"]
                + " total expected "
                + str(item["estimate_hours"])
                + " got "
                + str(item_sums.get(item["name"]))
            )
    add_check(
        prefix + ".item_total_hours",
        not sum_issues,
        "; ".join(sum_issues),
    )

    schedule_issues = []
    capacities = {team["name"]: team["capacity_per_day"] for team in spec["teams"]}
    team_day_usage = {}

    for tid, task in actual_map.items():
        start_day = task.get("start_day")
        finish_day = task.get("finish_day")
        if (
            type(start_day) is not int
            or type(finish_day) is not int
            or start_day < 1
            or finish_day < 1
            or start_day != finish_day
        ):
            schedule_issues.append(
                tid
                + " invalid start/finish "
                + repr(start_day)
                + "/"
                + repr(finish_day)
            )
        else:
            team = task.get("team")
            if team not in capacities:
                schedule_issues.append(tid + " unknown team in output")
            else:
                key = (team, start_day)
                team_day_usage[key] = team_day_usage.get(key, 0) + task.get(
                    "hours", 0
                )

        deps = task.get("depends_on")
        if isinstance(deps, list) and type(start_day) is int:
            for dep in deps:
                dep_task = actual_map.get(dep)
                if not isinstance(dep_task, dict):
                    schedule_issues.append(tid + " missing dependency task " + str(dep))
                else:
                    dep_finish = dep_task.get("finish_day")
                    if type(dep_finish) is not int or start_day <= dep_finish:
                        schedule_issues.append(
                            tid
                            + " starts "
                            + repr(start_day)
                            + " but dependency "
                            + str(dep)
                            + " finishes "
                            + repr(dep_finish)
                        )

    for (team, day), used in team_day_usage.items():
        if used > capacities.get(team, 0):
            schedule_issues.append(
                "team "
                + team
                + " day "
                + str(day)
                + " uses "
                + str(used)
                + " > "
                + str(capacities.get(team))
            )

    add_check(
        prefix + ".schedule_constraints",
        not schedule_issues,
        "; ".join(schedule_issues[:5]),
    )

    finish_days = []
    for task in actual_map.values():
        fd = task.get("finish_day")
        if type(fd) is int:
            finish_days.append(fd)
    max_finish = max(finish_days) if finish_days else None
    add_check(
        prefix + ".project_finish_day",
        max_finish is not None and data.get("project_finish_day") == max_finish,
        "expected "
        + repr(max_finish)
        + " got "
        + repr(data.get("project_finish_day")),
    )

    expected_feasible = (
        max_finish is not None and max_finish <= spec["deadline_day"]
    )
    add_check(
        prefix + ".feasible_flag",
        data.get("feasible") is expected_feasible,
        "expected "
        + repr(expected_feasible)
        + " got "
        + repr(data.get("feasible")),
    )

    violations = data.get("violations")
    if expected_feasible:
        add_check(
            prefix + ".violations_empty",
            violations == [],
            "got " + repr(violations),
        )
    else:
        violation_text = json.dumps(violations, ensure_ascii=False)
        add_check(
            prefix + ".violations_deadline",
            isinstance(violations, list)
            and len(violations) > 0
            and "DEADLINE_EXCEEDED" in violation_text
            and str(max_finish) in violation_text
            and str(spec["deadline_day"]) in violation_text,
            "violations=" + repr(violations),
        )

    summary = data.get("summary")
    summary_ok = (
        isinstance(summary, dict)
        and summary.get("task_count") == len(expected_map)
        and summary.get("item_count") == len(spec["items"])
        and summary.get("team_count") == len(spec["teams"])
    )
    add_check(
        prefix + ".summary",
        summary_ok,
        "expected counts "
        + repr((len(expected_map), len(spec["items"]), len(spec["teams"])))
        + " got "
        + repr(summary),
    )

    critical = compute_critical_path(actual_map)
    if critical is None:
        add_check(prefix + ".critical_path", False, "could not compute critical path")
        add_check(prefix + ".critical_path_hours", False, "could not compute critical path")
    else:
        best_path, best_weight = critical
        add_check(
            prefix + ".critical_path_hours",
            data.get("critical_path_hours") == best_weight
            and type(data.get("critical_path_hours")) is int,
            "expected "
            + repr(best_weight)
            + " got "
            + repr(data.get("critical_path_hours")),
        )
        add_check(
            prefix + ".critical_path",
            data.get("critical_path") == best_path,
            "expected "
            + repr(best_path)
            + " got "
            + repr(data.get("critical_path")),
        )


def test_positive_and_determinism(workspace, tmpdir):
    spec_path = os.path.join(tmpdir, "positive_spec.json")
    out_path = os.path.join(tmpdir, "positive_out.json")
    write_json(spec_path, base_spec())

    cp = run_cli(workspace, ["plan", "--spec", spec_path, "--out", out_path])
    add_check(
        "positive.exit_code_0",
        cp.returncode == 0,
        "rc=" + str(cp.returncode) + " stderr=" + decode_bytes(cp.stderr),
    )

    raw, data, err = read_json_file(out_path)
    add_check("positive.output_written", data is not None, err)
    if data is None:
        return

    validate_plan("positive", base_spec(), data)

    actual = actual_task_map(data)
    expected_days = {
        "impl:api": (1, 1),
        "check:api:unit": (2, 2),
        "check:api:integration": (2, 2),
        "impl:ui": (3, 3),
        "check:ui:unit": (4, 4),
    }
    day_issues = []
    for tid, pair in expected_days.items():
        task = actual.get(tid)
        if not isinstance(task, dict):
            day_issues.append("missing " + tid)
        elif (task.get("start_day"), task.get("finish_day")) != pair:
            day_issues.append(
                tid
                + " expected "
                + repr(pair)
                + " got "
                + repr((task.get("start_day"), task.get("finish_day")))
            )
    add_check(
        "positive.schedule_exact",
        not day_issues,
        "; ".join(day_issues),
    )

    expected_hours = {
        "impl:api": 6,
        "check:api:unit": 2,
        "check:api:integration": 2,
        "impl:ui": 4,
        "check:ui:unit": 2,
    }
    hour_issues = []
    for tid, hours in expected_hours.items():
        task = actual.get(tid)
        if not isinstance(task, dict) or task.get("hours") != hours:
            hour_issues.append(tid + " expected " + str(hours))
    ui_impl = actual.get("impl:ui", {})
    ui_deps = ui_impl.get("depends_on") if isinstance(ui_impl, dict) else None
    expected_ui_deps = {
        "impl:api",
        "check:api:unit",
        "check:api:integration",
    }
    if not isinstance(ui_deps, list) or set(ui_deps) != expected_ui_deps:
        hour_issues.append("impl:ui dependencies wrong: " + repr(ui_deps))
    if data.get("project_finish_day") != 4 or data.get("feasible") is not True:
        hour_issues.append("project_finish_day/feasible mismatch")
    if data.get("violations") != []:
        hour_issues.append("violations not empty")
    add_check(
        "positive.example_values",
        not hour_issues,
        "; ".join(hour_issues),
    )

    first_bytes = raw
    cp2 = run_cli(workspace, ["plan", "--spec", spec_path, "--out", out_path])
    add_check(
        "determinism.second_exit_0",
        cp2.returncode == 0,
        "rc=" + str(cp2.returncode) + " stderr=" + decode_bytes(cp2.stderr),
    )
    if os.path.exists(out_path):
        with open(out_path, "rb") as f:
            second_bytes = f.read()
        add_check(
            "determinism.bytes_identical",
            second_bytes == first_bytes,
            "output bytes differ between repeated runs",
        )
    else:
        add_check(
            "determinism.bytes_identical",
            False,
            "second run did not produce output",
        )


def test_infeasible(workspace, tmpdir):
    spec = base_spec()
    spec["deadline_day"] = 3
    spec_path = os.path.join(tmpdir, "infeasible_spec.json")
    out_path = os.path.join(tmpdir, "infeasible_out.json")
    write_json(spec_path, spec)

    cp = run_cli(workspace, ["plan", "--spec", spec_path, "--out", out_path])
    add_check(
        "infeasible.exit_code_3",
        cp.returncode == 3,
        "rc=" + str(cp.returncode) + " stderr=" + decode_bytes(cp.stderr),
    )
    raw, data, err = read_json_file(out_path)
    add_check("infeasible.output_written", data is not None, err)
    if data is None:
        return

    validate_plan("infeasible", spec, data)
    add_check(
        "infeasible.finish_and_flag",
        data.get("project_finish_day") == 4 and data.get("feasible") is False,
        "finish="
        + repr(data.get("project_finish_day"))
        + " feasible="
        + repr(data.get("feasible")),
    )
    add_check(
        "infeasible.has_full_tasks",
        isinstance(data.get("tasks"), list) and len(data.get("tasks")) == 5,
        "tasks count="
        + (
            str(len(data.get("tasks")))
            if isinstance(data.get("tasks"), list)
            else "not-list"
        ),
    )


def expect_domain_error(workspace, tmpdir, label, spec, code_prefix):
    spec_path = os.path.join(tmpdir, label + "_spec.json")
    out_path = os.path.join(tmpdir, label + "_out.json")
    write_json(spec_path, spec)

    cp = run_cli(workspace, ["plan", "--spec", spec_path, "--out", out_path])
    stderr_text = decode_bytes(cp.stderr)

    add_check(
        label + ".exit_code_2",
        cp.returncode == 2,
        "rc=" + str(cp.returncode) + " stderr=" + stderr_text,
    )
    add_check(
        label + ".stderr_code_prefix",
        stderr_text.lstrip().startswith(code_prefix),
        "expected prefix "
        + repr(code_prefix)
        + " stderr="
        + repr(stderr_text),
    )
    add_check(
        label + ".no_output_file",
        not os.path.exists(out_path),
        "output file was written for domain error",
    )


def test_domain_errors(workspace, tmpdir):
    cases = []

    spec = base_spec()
    spec["items"][0]["depends_on"] = ["ui"]
    cases.append(("cycle", spec, "DEPENDENCY_CYCLE:"))

    spec = base_spec()
    spec["items"][0]["team"] = "ghost"
    cases.append(("unknown_team", spec, "UNKNOWN_TEAM:"))

    spec = base_spec()
    spec["items"][0]["estimate_hours"] = 100
    cases.append(("task_too_large", spec, "TASK_TOO_LARGE:"))

    spec = base_spec()
    spec["items"][0]["estimate_hours"] = 1
    cases.append(("invalid_estimate", spec, "INVALID_ESTIMATE:"))

    spec = base_spec()
    spec["items"][0]["required_checks"] = ["unit", "performance"]
    cases.append(("unknown_check", spec, "INVALID_INPUT:"))

    spec = base_spec()
    spec["items"].append(copy.deepcopy(spec["items"][0]))
    cases.append(("duplicate_item", spec, "DUPLICATE_ITEM:"))

    spec = base_spec()
    spec["teams"].append(copy.deepcopy(spec["teams"][0]))
    cases.append(("duplicate_team", spec, "DUPLICATE_ITEM:"))

    spec = base_spec()
    spec["project"] = ""
    cases.append(("empty_project", spec, "INVALID_INPUT:"))

    spec = base_spec()
    spec["deadline_day"] = 0
    cases.append(("zero_deadline", spec, "INVALID_INPUT:"))

    spec = base_spec()
    spec["teams"][0]["capacity_per_day"] = 0
    cases.append(("zero_capacity", spec, "INVALID_INPUT:"))

    spec = base_spec()
    spec["items"][0]["estimate_hours"] = 0
    cases.append(("zero_estimate", spec, "INVALID_INPUT:"))

    spec = base_spec()
    spec["items"][0]["required_checks"] = []
    cases.append(("empty_checks", spec, "INVALID_INPUT:"))

    spec = base_spec()
    spec["items"] = []
    cases.append(("empty_items", spec, "INVALID_INPUT:"))

    spec = base_spec()
    spec["items"][0]["depends_on"] = ["missing_item"]
    cases.append(("unknown_dependency", spec, "INVALID_INPUT:"))

    spec = base_spec()
    del spec["items"][0]["estimate_hours"]
    cases.append(("missing_item_field", spec, "INVALID_INPUT:"))

    spec = base_spec()
    spec["teams"] = []
    spec["items"] = []
    cases.append(("empty_teams_and_items", spec, "INVALID_INPUT:"))

    for label, spec, code_prefix in cases:
        expect_domain_error(workspace, tmpdir, label, spec, code_prefix)


def test_split_and_capacity_boundary(workspace, tmpdir):
    spec = {
        "project": "split-check",
        "deadline_day": 2,
        "teams": [{"name": "solo", "capacity_per_day": 6}],
        "items": [
            {
                "name": "x",
                "team": "solo",
                "estimate_hours": 10,
                "depends_on": [],
                "required_checks": ["docs", "security", "unit"],
            }
        ],
    }
    spec_path = os.path.join(tmpdir, "split_spec.json")
    out_path = os.path.join(tmpdir, "split_out.json")
    write_json(spec_path, spec)

    cp = run_cli(workspace, ["plan", "--spec", spec_path, "--out", out_path])
    add_check(
        "split_and_boundary.exit_code_0",
        cp.returncode == 0,
        "rc=" + str(cp.returncode) + " stderr=" + decode_bytes(cp.stderr),
    )
    raw, data, err = read_json_file(out_path)
    add_check("split_and_boundary.output_written", data is not None, err)
    if data is None:
        return

    validate_plan("split_and_boundary", spec, data)
    actual = actual_task_map(data)
    expected_hours = {
        "impl:x": 6,
        "check:x:unit": 2,
        "check:x:security": 1,
        "check:x:docs": 1,
    }
    issues = []
    if set(actual.keys()) != set(expected_hours.keys()):
        issues.append("task ids=" + repr(sorted(actual.keys())))
    for tid, hours in expected_hours.items():
        if actual.get(tid, {}).get("hours") != hours:
            issues.append(tid + " hours=" + repr(actual.get(tid, {}).get("hours")))
    if actual.get("impl:x", {}).get("start_day") != 1:
        issues.append("impl:x not day 1")
    for tid in ["check:x:unit", "check:x:security", "check:x:docs"]:
        if actual.get(tid, {}).get("start_day") != 2:
            issues.append(tid + " not day 2")
    add_check(
        "split_and_boundary.canonical_distribution_and_equal_capacity",
        not issues,
        "; ".join(issues),
    )


def test_greedy_skip_and_order(workspace, tmpdir):
    spec = {
        "project": "greedy",
        "deadline_day": 4,
        "teams": [{"name": "solo", "capacity_per_day": 8}],
        "items": [
            {
                "name": "alpha",
                "team": "solo",
                "estimate_hours": 10,
                "depends_on": [],
                "required_checks": ["unit", "integration"],
            },
            {
                "name": "beta",
                "team": "solo",
                "estimate_hours": 10,
                "depends_on": [],
                "required_checks": ["unit", "integration"],
            },
        ],
    }
    spec_path = os.path.join(tmpdir, "greedy_spec.json")
    out_path = os.path.join(tmpdir, "greedy_out.json")
    write_json(spec_path, spec)

    cp = run_cli(workspace, ["plan", "--spec", spec_path, "--out", out_path])
    add_check(
        "greedy.exit_code_0",
        cp.returncode == 0,
        "rc=" + str(cp.returncode) + " stderr=" + decode_bytes(cp.stderr),
    )
    raw, data, err = read_json_file(out_path)
    add_check("greedy.output_written", data is not None, err)
    if data is None:
        return

    validate_plan("greedy", spec, data)
    actual = actual_task_map(data)
    expected_days = {
        "impl:alpha": 1,
        "check:alpha:unit": 2,
        "check:alpha:integration": 2,
        "impl:beta": 3,
        "check:beta:unit": 4,
        "check:beta:integration": 4,
    }
    issues = []
    for tid, day in expected_days.items():
        if actual.get(tid, {}).get("start_day") != day:
            issues.append(
                tid
                + " expected day "
                + str(day)
                + " got "
                + repr(actual.get(tid, {}).get("start_day"))
            )
    add_check(
        "greedy.skip_and_candidate_order",
        not issues,
        "; ".join(issues),
    )


def main():
    if len(sys.argv) < 2:
        add_check("arguments.workspace", False, "usage: python3 check.py <workspace_dir>")
        print(
            json.dumps(
                {"pass": False, "checks": CHECKS, "failures": FAILURES},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        return 1

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        add_check(
            "arguments.workspace_exists",
            False,
            "workspace directory does not exist: " + workspace,
        )
        print(
            json.dumps(
                {"pass": False, "checks": CHECKS, "failures": FAILURES},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        return 1

    tests = [
        ("positive_and_determinism", test_positive_and_determinism),
        ("infeasible", test_infeasible),
        ("domain_errors", test_domain_errors),
        ("split_and_capacity_boundary", test_split_and_capacity_boundary),
        ("greedy_skip_and_order", test_greedy_skip_and_order),
    ]

    try:
        with tempfile.TemporaryDirectory(prefix="delivery_planner_check_") as tmpdir:
            for test_name, test_func in tests:
                try:
                    test_func(workspace, tmpdir)
                except Exception as exc:
                    add_check(
                        test_name + ".exception",
                        False,
                        repr(exc),
                    )
    except Exception as exc:
        add_check("temporary_directory", False, repr(exc))

    ok = len(FAILURES) == 0
    result = {
        "pass": ok,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
