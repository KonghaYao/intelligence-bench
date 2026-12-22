#!/usr/bin/env python3
import copy
import heapq
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

CHECKS = []
FAILURES = []


def add_check(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        msg = name
        if detail:
            msg += ": " + str(detail)
        FAILURES.append(msg)


def decode_bytes(data):
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return str(data)


def derive_graph(dep_map):
    ids = list(dep_map.keys())
    layers = {}
    visiting = set()

    def calc(node):
        if node in layers:
            return layers[node]
        if node in visiting:
            raise ValueError("cycle in dependency map")
        visiting.add(node)
        deps = set(dep_map.get(node, []))
        if deps:
            value = 1 + max(calc(dep) for dep in deps)
        else:
            value = 0
        visiting.remove(node)
        layers[node] = value
        return value

    for node in ids:
        calc(node)

    max_layer = max(layers.values()) if layers else 0
    stages = [[] for _ in range(max_layer + 1)]
    for node, layer in layers.items():
        stages[layer].append(node)
    for stage in stages:
        stage.sort()

    reverse = {node: [] for node in ids}
    indegree = {}
    for node in ids:
        deps = set(dep_map.get(node, []))
        indegree[node] = len(deps)
        for dep in deps:
            if dep not in reverse:
                raise ValueError("unknown dependency " + str(dep))
            reverse[dep].append(node)

    heap = [node for node in ids if indegree[node] == 0]
    heapq.heapify(heap)
    topo = []
    while heap:
        node = heapq.heappop(heap)
        topo.append(node)
        for nxt in sorted(reverse[node]):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(heap, nxt)

    if len(topo) != len(ids):
        raise ValueError("cycle in dependency map")

    max_parallelism = max((len(stage) for stage in stages), default=0)
    return stages, topo, max_parallelism


def expected_kind(task_id):
    if task_id == "cleanup-shims":
        return "cleanup"
    if task_id.startswith("move:"):
        return "move"
    if task_id.startswith("compat:"):
        return "compat"
    if task_id.startswith("verify:"):
        return "verify"
    if task_id.startswith("repoint:"):
        return "repoint"
    return None


def check_full_plan(
    label,
    plan,
    project_name,
    expected_components,
    expected_dep_map,
    expected_component_owners,
    expected_moves,
    expected_repoint_ids,
    expected_module_count,
):
    if not isinstance(plan, dict):
        add_check(label + "_plan_object", False, "plan is not a JSON object")
        return

    add_check(
        label + "_project",
        plan.get("project") == project_name,
        "expected project=%r got %r" % (project_name, plan.get("project")),
    )

    # Components.
    component_issues = []
    actual_components = {}
    raw_components = plan.get("components")
    if not isinstance(raw_components, list):
        component_issues.append("components is not a list")
    else:
        for item in raw_components:
            if not isinstance(item, dict):
                component_issues.append("component entry is not an object")
                continue
            cid = item.get("component_id")
            mods = item.get("modules")
            cyclic = item.get("cyclic")
            if not isinstance(cid, str) or not isinstance(mods, list) or not isinstance(cyclic, bool):
                component_issues.append("bad component fields for %r" % (cid,))
                continue
            if cid in actual_components:
                component_issues.append("duplicate component_id %r" % (cid,))
            if len(mods) != len(set(mods)):
                component_issues.append("duplicate modules in component %r" % (cid,))
            if not all(isinstance(x, str) for x in mods):
                component_issues.append("non-string module in component %r" % (cid,))
            actual_components[cid] = {
                "modules": set(mods),
                "cyclic": cyclic,
                "raw_modules": mods,
            }

    if set(actual_components.keys()) != set(expected_components.keys()):
        component_issues.append(
            "component ids expected=%r got=%r"
            % (sorted(expected_components.keys()), sorted(actual_components.keys()))
        )
    else:
        for cid, expected in expected_components.items():
            actual = actual_components[cid]
            if actual["modules"] != set(expected["modules"]):
                component_issues.append(
                    "component %s modules expected=%r got=%r"
                    % (cid, sorted(expected["modules"]), sorted(actual["modules"]))
                )
            if actual["cyclic"] != expected["cyclic"]:
                component_issues.append(
                    "component %s cyclic expected=%r got=%r"
                    % (cid, expected["cyclic"], actual["cyclic"])
                )
    add_check(label + "_components", not component_issues, "; ".join(component_issues[:8]))

    # Tasks presence and ordering.
    raw_tasks = plan.get("tasks")
    task_map = {}
    raw_task_ids = []
    task_issues = []
    required_fields = {
        "id",
        "kind",
        "owner",
        "modules",
        "depends_on",
        "moves",
        "acceptance",
        "rollback",
    }

    if not isinstance(raw_tasks, list):
        task_issues.append("tasks is not a list")
    else:
        for task in raw_tasks:
            if not isinstance(task, dict):
                task_issues.append("task entry is not an object")
                continue
            tid = task.get("id")
            raw_task_ids.append(tid)
            if not isinstance(tid, str):
                task_issues.append("task id is not a string")
                continue
            if tid in task_map:
                task_issues.append("duplicate task id %r" % (tid,))
            task_map[tid] = task
            missing = required_fields - set(task.keys())
            if missing:
                task_issues.append("task %s missing fields %r" % (tid, sorted(missing)))
            if not isinstance(task.get("kind"), str):
                task_issues.append("task %s kind is not a string" % tid)
            if not isinstance(task.get("owner"), str) or not task.get("owner"):
                task_issues.append("task %s owner is not a nonempty string" % tid)
            if not isinstance(task.get("modules"), list):
                task_issues.append("task %s modules is not a list" % tid)
            if not isinstance(task.get("depends_on"), list):
                task_issues.append("task %s depends_on is not a list" % tid)

    expected_ids = sorted(expected_dep_map.keys())
    add_check(
        label + "_task_ids_sorted_and_count",
        (not task_issues or all("duplicate task id" not in x and "missing fields" not in x for x in task_issues))
        and isinstance(raw_tasks, list)
        and raw_task_ids == sorted(raw_task_ids)
        and len(raw_task_ids) == len(expected_ids)
        and set(raw_task_ids) == set(expected_ids),
        "expected_ids=%r got_ids=%r issues=%r"
        % (expected_ids, raw_task_ids, task_issues[:8]),
    )

    add_check(
        label + "_task_required_fields",
        isinstance(raw_tasks, list) and not task_issues,
        "; ".join(task_issues[:8]),
    )

    # Kinds.
    kind_issues = []
    for tid in expected_ids:
        task = task_map.get(tid)
        if not isinstance(task, dict):
            kind_issues.append("missing task %s" % tid)
            continue
        expected_kind_value = expected_kind(tid)
        if task.get("kind") != expected_kind_value:
            kind_issues.append(
                "task %s kind expected=%r got=%r"
                % (tid, expected_kind_value, task.get("kind"))
            )
    add_check(label + "_task_kinds", not kind_issues, "; ".join(kind_issues[:8]))

    # Dependencies exact.
    dep_issues = []
    for tid, expected_deps in expected_dep_map.items():
        task = task_map.get(tid)
        if not isinstance(task, dict):
            dep_issues.append("missing task %s" % tid)
            continue
        deps = task.get("depends_on")
        if not isinstance(deps, list):
            dep_issues.append("task %s depends_on not list" % tid)
            continue
        if len(deps) != len(set(deps)):
            dep_issues.append("task %s has duplicate dependencies" % tid)
        if set(deps) != set(expected_deps):
            dep_issues.append(
                "task %s deps expected=%r got=%r"
                % (tid, sorted(expected_deps), sorted(deps))
            )
    add_check(label + "_dependencies_exact", not dep_issues, "; ".join(dep_issues[:8]))

    # moves field.
    move_issues = []
    for tid in expected_ids:
        task = task_map.get(tid)
        if not isinstance(task, dict):
            move_issues.append("missing task %s" % tid)
            continue
        moves_value = task.get("moves")
        if tid.startswith("move:"):
            expected_pairs = expected_moves.get(tid)
            if expected_pairs is None:
                move_issues.append("no expected moves for %s" % tid)
                continue
            if not isinstance(moves_value, dict):
                move_issues.append("%s moves is not object" % tid)
                continue
            from_list = moves_value.get("from")
            to_list = moves_value.get("to")
            if not isinstance(from_list, list) or not isinstance(to_list, list):
                move_issues.append("%s moves.from/to not arrays" % tid)
                continue
            if len(from_list) != len(to_list):
                move_issues.append("%s from/to length mismatch" % tid)
                continue
            actual_pairs = list(zip(from_list, to_list))
            if sorted(actual_pairs, key=lambda p: (str(p[0]), str(p[1]))) != sorted(
                expected_pairs, key=lambda p: (str(p[0]), str(p[1]))
            ):
                move_issues.append(
                    "%s moves expected=%r got=%r"
                    % (tid, sorted(expected_pairs), sorted(actual_pairs))
                )
        else:
            if moves_value != []:
                move_issues.append("%s non-move moves must be [] got=%r" % (tid, moves_value))
    add_check(label + "_moves_contract", not move_issues, "; ".join(move_issues[:8]))

    # Component task modules and owners.
    comp_task_issues = []
    for cid, comp in expected_components.items():
        expected_modules = set(comp["modules"])
        expected_owner = expected_component_owners[cid]
        for prefix in ("move", "compat", "verify"):
            tid = prefix + ":" + cid
            task = task_map.get(tid)
            if not isinstance(task, dict):
                comp_task_issues.append("missing %s" % tid)
                continue
            mods = task.get("modules")
            if not isinstance(mods, list) or set(mods) != expected_modules:
                comp_task_issues.append(
                    "%s modules expected=%r got=%r"
                    % (tid, sorted(expected_modules), mods)
                )
            if task.get("owner") != expected_owner:
                comp_task_issues.append(
                    "%s owner expected=%r got=%r"
                    % (tid, expected_owner, task.get("owner"))
                )
    add_check(
        label + "_component_task_modules_and_owners",
        not comp_task_issues,
        "; ".join(comp_task_issues[:8]),
    )

    # Repoint/cleanup basic fields.
    extra_task_issues = []
    for module_id in expected_repoint_ids:
        tid = "repoint:" + module_id
        task = task_map.get(tid)
        if not isinstance(task, dict):
            extra_task_issues.append("missing %s" % tid)
            continue
        mods = task.get("modules")
        if not isinstance(mods, list) or module_id not in mods:
            extra_task_issues.append("%s modules must contain %s" % (tid, module_id))
        owner = task.get("owner")
        if not isinstance(owner, str) or not owner:
            extra_task_issues.append("%s owner invalid" % tid)

    cleanup_task = task_map.get("cleanup-shims")
    if not isinstance(cleanup_task, dict):
        extra_task_issues.append("missing cleanup-shims")
    else:
        if not isinstance(cleanup_task.get("modules"), list):
            extra_task_issues.append("cleanup-shims modules invalid")
        owner = cleanup_task.get("owner")
        if not isinstance(owner, str) or not owner:
            extra_task_issues.append("cleanup-shims owner invalid")

    add_check(
        label + "_repoint_and_cleanup_basic",
        not extra_task_issues,
        "; ".join(extra_task_issues[:8]),
    )

    # Derived stages/topological order.
    try:
        expected_stages, expected_topo, expected_max_parallelism = derive_graph(expected_dep_map)
        derived_error = None
    except Exception as exc:
        expected_stages = []
        expected_topo = []
        expected_max_parallelism = 0
        derived_error = str(exc)

    if derived_error:
        add_check(label + "_expected_derived_graph", False, derived_error)
    else:
        actual_stages = plan.get("stages")
        stage_ok = actual_stages == expected_stages
        add_check(
            label + "_stages_exact",
            stage_ok,
            "expected=%r got=%r" % (expected_stages, actual_stages),
        )

        actual_topo = plan.get("topological_order")
        topo_ok = actual_topo == expected_topo
        add_check(
            label + "_topological_order_exact",
            topo_ok,
            "expected=%r got=%r" % (expected_topo, actual_topo),
        )

        # Summary.
        summary = plan.get("summary")
        summary_issues = []
        if not isinstance(summary, dict):
            summary_issues.append("summary is not an object")
        else:
            cyclic_count = sum(1 for c in expected_components.values() if c["cyclic"])
            expected_summary = {
                "module_count": expected_module_count,
                "component_count": len(expected_components),
                "cyclic_component_count": cyclic_count,
                "task_count": len(expected_ids),
                "max_parallelism": expected_max_parallelism,
            }
            for key, expected_value in expected_summary.items():
                if summary.get(key) != expected_value:
                    summary_issues.append(
                        "summary.%s expected=%r got=%r"
                        % (key, expected_value, summary.get(key))
                    )
        add_check(
            label + "_summary",
            not summary_issues,
            "; ".join(summary_issues[:8]),
        )


def main():
    if len(sys.argv) < 2:
        add_check("workspace_argument", False, "usage: python3 check.py <workspace_dir>")
        return 1

    workspace = Path(sys.argv[1]).resolve()
    add_check("workspace_is_directory", workspace.is_dir(), str(workspace))
    if not workspace.is_dir():
        return 1

    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    def run_cli(args, timeout=30):
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "refactor_planner"] + list(args),
                cwd=str(workspace),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
            return proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as exc:
            return 124, exc.stdout or b"", (exc.stderr or b"") + b"\nTIMEOUT"
        except Exception as exc:
            return 125, b"", ("SUBPROCESS_ERROR: %s" % exc).encode("utf-8", "replace")

    with tempfile.TemporaryDirectory(prefix="refactor_planner_check_") as td:
        temp_dir = Path(td)
        json_counter = [0]

        def write_json_file(path, value):
            path.write_text(
                json.dumps(value, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )

        def fresh_path(suffix=".json"):
            json_counter[0] += 1
            return temp_dir / ("fixture_%03d%s" % (json_counter[0], suffix))

        # ------------------------------------------------------------------
        # Primary acceptance graph.
        # ------------------------------------------------------------------
        base_graph = {
            "project": "shop",
            "modules": [
                {
                    "id": "a",
                    "imports": ["b"],
                    "move_to": "core.a",
                    "owner": "team-a",
                    "loc": 10,
                },
                {
                    "id": "b",
                    "imports": ["a"],
                    "move_to": "core.b",
                    "owner": "team-a",
                    "loc": 20,
                },
                {
                    "id": "c",
                    "imports": ["a"],
                    "move_to": "core.c",
                    "owner": "team-c",
                    "loc": 30,
                },
                {
                    "id": "d",
                    "imports": ["b"],
                    "owner": "team-d",
                    "loc": 40,
                },
            ],
        }

        base_graph_path = temp_dir / "base_graph.json"
        write_json_file(base_graph_path, base_graph)
        base_plan_path = temp_dir / "base_plan.json"

        rc, stdout, stderr = run_cli(
            ["plan", "--graph", str(base_graph_path), "--out", str(base_plan_path)]
        )
        add_check(
            "base_plan_exit_zero",
            rc == 0,
            "rc=%r stderr=%r" % (rc, decode_bytes(stderr)[:500]),
        )
        add_check(
            "base_plan_output_exists",
            base_plan_path.is_file(),
            "output missing",
        )

        base_plan = None
        if base_plan_path.is_file():
            try:
                base_plan = json.loads(base_plan_path.read_text(encoding="utf-8"))
                add_check("base_plan_valid_json", isinstance(base_plan, dict), "not object")
            except Exception as exc:
                add_check("base_plan_valid_json", False, str(exc))
        else:
            add_check("base_plan_valid_json", False, "output file missing")

        base_expected_components = {
            "a": {"modules": {"a", "b"}, "cyclic": True},
            "c": {"modules": {"c"}, "cyclic": False},
        }
        base_expected_deps = {
            "move:a": [],
            "compat:a": ["move:a"],
            "verify:a": ["compat:a"],
            "move:c": ["compat:a"],
            "compat:c": ["move:c"],
            "verify:c": ["compat:c"],
            "repoint:d": ["compat:a"],
            "cleanup-shims": ["verify:a", "verify:c", "repoint:d"],
        }
        base_component_owners = {"a": "team-a", "c": "team-c"}
        base_expected_moves = {
            "move:a": [("a", "core.a"), ("b", "core.b")],
            "move:c": [("c", "core.c")],
        }

        if base_plan is not None:
            try:
                check_full_plan(
                    "base",
                    base_plan,
                    "shop",
                    base_expected_components,
                    base_expected_deps,
                    base_component_owners,
                    base_expected_moves,
                    ["d"],
                    4,
                )
                if isinstance(base_plan.get("summary"), dict):
                    add_check(
                        "base_summary_task_count_8",
                        base_plan["summary"].get("task_count") == 8,
                        "got=%r" % (base_plan["summary"].get("task_count"),),
                    )
                else:
                    add_check("base_summary_task_count_8", False, "no summary")
            except Exception as exc:
                add_check("base_plan_checks_exception", False, str(exc))

        # Repeated run must be byte-for-byte identical.
        second_plan_path = temp_dir / "base_plan_second.json"
        rc2, stdout2, stderr2 = run_cli(
            ["plan", "--graph", str(base_graph_path), "--out", str(second_plan_path)]
        )
        repeat_ok = False
        repeat_detail = "rc2=%r" % (rc2,)
        if rc2 == 0 and base_plan_path.is_file() and second_plan_path.is_file():
            first_bytes = base_plan_path.read_bytes()
            second_bytes = second_plan_path.read_bytes()
            repeat_ok = first_bytes == second_bytes
            if not repeat_ok:
                repeat_detail = "output bytes differ"
        else:
            repeat_detail += " stderr=%r" % decode_bytes(stderr2)[:300]
        add_check("repeat_plan_bytes_identical", repeat_ok, repeat_detail)

        # Validate valid plan.
        rc_v, out_v, err_v = run_cli(
            ["validate", "--plan", str(base_plan_path)]
        )
        add_check(
            "validate_valid_plan",
            rc_v == 0 and decode_bytes(out_v).strip() == "VALID",
            "rc=%r stdout=%r stderr=%r"
            % (rc_v, decode_bytes(out_v)[:200], decode_bytes(err_v)[:300]),
        )

        # Validate invalid mutations.
        def run_invalid_validate_case(name, plan_obj=None, raw_text=None):
            path = fresh_path(".json")
            if raw_text is not None:
                path.write_text(raw_text, encoding="utf-8")
            else:
                write_json_file(path, plan_obj)
            rc_i, out_i, err_i = run_cli(["validate", "--plan", str(path)])
            err_text = decode_bytes(err_i)
            out_text = decode_bytes(out_i)
            ok = rc_i != 0 and "INVALID_PLAN:" in err_text
            add_check(
                name,
                ok,
                "rc=%r stderr=%r stdout=%r"
                % (rc_i, err_text[:300], out_text[:200]),
            )

        if isinstance(base_plan, dict):
            # Delete one cleanup dependency and recompute generic derived fields.
            p = copy.deepcopy(base_plan)
            cleanup = None
            for task in p.get("tasks", []):
                if isinstance(task, dict) and task.get("id") == "cleanup-shims":
                    cleanup = task
                    break
            if isinstance(cleanup, dict) and isinstance(cleanup.get("depends_on"), list):
                removed = False
                for target_dep in ("verify:a", "verify:c", "repoint:d"):
                    if target_dep in cleanup["depends_on"]:
                        cleanup["depends_on"].remove(target_dep)
                        removed = True
                        break
                if removed:
                    try:
                        dep_map = {
                            t["id"]: list(t.get("depends_on", []))
                            for t in p.get("tasks", [])
                            if isinstance(t, dict) and isinstance(t.get("id"), str)
                        }
                        stages, topo, max_par = derive_graph(dep_map)
                        p["stages"] = stages
                        p["topological_order"] = topo
                        if isinstance(p.get("summary"), dict):
                            p["summary"]["max_parallelism"] = max_par
                    except Exception:
                        pass
                run_invalid_validate_case("validate_rejects_missing_cleanup_dependency", p)
            else:
                add_check("validate_rejects_missing_cleanup_dependency", False, "setup failed")

            # Inject a dependency cycle: move:a depends on compat:a, while compat:a depends on move:a.
            p = copy.deepcopy(base_plan)
            found = False
            for task in p.get("tasks", []):
                if isinstance(task, dict) and task.get("id") == "move:a":
                    if isinstance(task.get("depends_on"), list):
                        task["depends_on"].append("compat:a")
                        found = True
                    break
            if found:
                run_invalid_validate_case("validate_rejects_injected_cycle", p)
            else:
                add_check("validate_rejects_injected_cycle", False, "setup failed")

            # Unknown dependency.
            p = copy.deepcopy(base_plan)
            found = False
            for task in p.get("tasks", []):
                if isinstance(task, dict) and task.get("id") == "move:c":
                    if isinstance(task.get("depends_on"), list):
                        task["depends_on"].append("does-not-exist")
                        found = True
                    break
            if found:
                run_invalid_validate_case("validate_rejects_unknown_dependency", p)
            else:
                add_check("validate_rejects_unknown_dependency", False, "setup failed")

            # Component membership inconsistency while leaving tasks/topology intact.
            p = copy.deepcopy(base_plan)
            changed_component = False
            for comp in p.get("components", []):
                if isinstance(comp, dict) and comp.get("component_id") == "a":
                    mods = comp.get("modules")
                    if isinstance(mods, list) and "b" in mods:
                        mods.remove("b")
                        changed_component = True
                    break
            if changed_component:
                run_invalid_validate_case("validate_rejects_component_member_mismatch", p)
            else:
                add_check("validate_rejects_component_member_mismatch", False, "setup failed")

            # Stage inconsistency only.
            p = copy.deepcopy(base_plan)
            stages = p.get("stages")
            changed_stage = False
            if (
                isinstance(stages, list)
                and len(stages) >= 2
                and isinstance(stages[0], list)
                and isinstance(stages[1], list)
                and stages[0]
                and stages[1]
            ):
                stages[0][0], stages[1][0] = stages[1][0], stages[0][0]
                changed_stage = True
            if changed_stage:
                run_invalid_validate_case("validate_rejects_stage_mismatch", p)
            else:
                add_check("validate_rejects_stage_mismatch", False, "setup failed")

            # Topological order inconsistency only.
            p = copy.deepcopy(base_plan)
            topo_order = p.get("topological_order")
            changed_topo = False
            if isinstance(topo_order, list) and len(topo_order) >= 2:
                topo_order[0], topo_order[1] = topo_order[1], topo_order[0]
                changed_topo = True
            if changed_topo:
                run_invalid_validate_case("validate_rejects_topology_mismatch", p)
            else:
                add_check("validate_rejects_topology_mismatch", False, "setup failed")
        else:
            for name in (
                "validate_rejects_missing_cleanup_dependency",
                "validate_rejects_injected_cycle",
                "validate_rejects_unknown_dependency",
                "validate_rejects_component_member_mismatch",
                "validate_rejects_stage_mismatch",
                "validate_rejects_topology_mismatch",
            ):
                add_check(name, False, "base plan unavailable")

        run_invalid_validate_case(
            "validate_rejects_malformed_plan_json",
            raw_text='{"project": "shop", "tasks": [',
        )

        # ------------------------------------------------------------------
        # Error handling for plan input.
        # ------------------------------------------------------------------
        error_case_counter = [0]

        def plan_error_case(name, graph_obj, expected_prefix, raw_text=None, preserve_out=False):
            error_case_counter[0] += 1
            graph_path = temp_dir / ("error_graph_%03d.json" % error_case_counter[0])
            if raw_text is not None:
                graph_path.write_text(raw_text, encoding="utf-8")
            else:
                write_json_file(graph_path, graph_obj)

            out_path = temp_dir / ("error_out_%03d.json" % error_case_counter[0])
            sentinel = b"SENTINEL-MUST-NOT-CHANGE"
            if preserve_out:
                out_path.write_bytes(sentinel)
            elif out_path.exists():
                out_path.unlink()

            rc_e, out_e, err_e = run_cli(
                ["plan", "--graph", str(graph_path), "--out", str(out_path)]
            )
            err_text = decode_bytes(err_e)

            if preserve_out:
                output_ok = out_path.is_file() and out_path.read_bytes() == sentinel
            else:
                output_ok = not out_path.exists()

            ok = rc_e == 2 and expected_prefix in err_text and output_ok
            add_check(
                name,
                ok,
                "rc=%r prefix=%r stderr=%r output_ok=%r"
                % (rc_e, expected_prefix, err_text[:300], output_ok),
            )

        def module_entry(module_id, imports=None, move_to=None, owner="owner", loc=1, include_move=True):
            entry = {
                "id": module_id,
                "imports": [] if imports is None else imports,
                "owner": owner,
                "loc": loc,
            }
            if include_move and move_to is not None:
                entry["move_to"] = move_to
            return entry

        # UNKNOWN_MODULE.
        unknown_graph = {
            "project": "p",
            "modules": [
                module_entry("a", imports=["missing"], move_to="new.a", loc=1)
            ],
        }
        plan_error_case(
            "plan_unknown_import_exit_2_prefix_no_output",
            unknown_graph,
            "UNKNOWN_MODULE:",
            preserve_out=True,
        )

        # DESTINATION_CONFLICT cases.
        duplicate_dest_graph = {
            "project": "p",
            "modules": [
                module_entry("a", imports=[], move_to="pkg.same", loc=1),
                module_entry("b", imports=[], move_to="pkg.same", loc=2),
            ],
        }
        plan_error_case(
            "plan_duplicate_destination_conflict",
            duplicate_dest_graph,
            "DESTINATION_CONFLICT:",
        )

        empty_dest_graph = {
            "project": "p",
            "modules": [module_entry("a", imports=[], move_to="", loc=1)],
        }
        plan_error_case(
            "plan_empty_destination_conflict",
            empty_dest_graph,
            "DESTINATION_CONFLICT:",
        )

        same_dest_graph = {
            "project": "p",
            "modules": [module_entry("a", imports=[], move_to="a", loc=1)],
        }
        plan_error_case(
            "plan_destination_equals_old_id_conflict",
            same_dest_graph,
            "DESTINATION_CONFLICT:",
        )

        existing_dest_graph = {
            "project": "p",
            "modules": [
                module_entry("a", imports=[], move_to="b", loc=1),
                module_entry("b", imports=[], move_to=None, loc=2),
            ],
        }
        plan_error_case(
            "plan_destination_conflicts_existing_module",
            existing_dest_graph,
            "DESTINATION_CONFLICT:",
        )

        # NO_MOVE_TARGETS.
        no_move_graph = {
            "project": "p",
            "modules": [
                module_entry("a", imports=[], move_to=None, loc=1),
                module_entry("b", imports=[], move_to=None, loc=2),
            ],
        }
        plan_error_case(
            "plan_no_move_targets",
            no_move_graph,
            "NO_MOVE_TARGETS:",
        )

        # INVALID_GRAPH cases.
        empty_project_graph = {
            "project": "",
            "modules": [module_entry("a", imports=[], move_to="pkg.a", loc=1)],
        }
        plan_error_case(
            "plan_invalid_empty_project",
            empty_project_graph,
            "INVALID_GRAPH:",
        )

        empty_modules_graph = {"project": "p", "modules": []}
        plan_error_case(
            "plan_invalid_empty_modules",
            empty_modules_graph,
            "INVALID_GRAPH:",
        )

        duplicate_id_graph = {
            "project": "p",
            "modules": [
                module_entry("a", imports=[], move_to="pkg.one", loc=1),
                module_entry("a", imports=[], move_to=None, loc=2),
            ],
        }
        plan_error_case(
            "plan_invalid_duplicate_module_id",
            duplicate_id_graph,
            "INVALID_GRAPH:",
        )

        bad_loc_graph = {
            "project": "p",
            "modules": [module_entry("a", imports=[], move_to="pkg.a", loc=0)],
        }
        plan_error_case(
            "plan_invalid_nonpositive_loc",
            bad_loc_graph,
            "INVALID_GRAPH:",
        )

        bad_imports_graph = {
            "project": "p",
            "modules": [
                module_entry("a", imports="b", move_to="pkg.a", loc=1),
                module_entry("b", imports=[], move_to=None, loc=2),
            ],
        }
        plan_error_case(
            "plan_invalid_imports_not_array",
            bad_imports_graph,
            "INVALID_GRAPH:",
        )

        missing_owner_graph = {
            "project": "p",
            "modules": [
                {
                    "id": "a",
                    "imports": [],
                    "move_to": "pkg.a",
                    "loc": 1,
                }
            ],
        }
        plan_error_case(
            "plan_invalid_missing_owner",
            missing_owner_graph,
            "INVALID_GRAPH:",
        )

        plan_error_case(
            "plan_invalid_malformed_json",
            None,
            "INVALID_GRAPH:",
            raw_text='{"project": "p", "modules": [',
        )

        # ------------------------------------------------------------------
        # Richer graph: self-cycle, mixed-owner SCC, deduplicated dependencies,
        # multiple external repoints, and no repoint for unrelated callers.
        # ------------------------------------------------------------------
        rich_graph = {
            "project": "rich",
            "modules": [
                module_entry("y", imports=["x"], move_to="pkg.y", owner="team-y", loc=11),
                module_entry("a", imports=["c"], move_to="pkg.a", owner="team-a", loc=12),
                module_entry("b", imports=[], move_to="pkg.b", owner="team-b", loc=13),
                module_entry("c", imports=[], move_to="pkg.c", owner="team-c", loc=14),
                module_entry("s", imports=["s"], move_to="pkg.s", owner="team-s", loc=15),
                module_entry("x", imports=["y"], move_to="pkg.x", owner="team-x", loc=16),
                module_entry("u", imports=[], move_to=None, owner="team-u", loc=17),
                module_entry(
                    "v",
                    imports=["a", "c", "s"],
                    move_to=None,
                    owner="team-v",
                    loc=18,
                ),
                module_entry(
                    "w",
                    imports=["x", "y", "a"],
                    move_to=None,
                    owner="team-w",
                    loc=19,
                ),
                module_entry("z", imports=["v"], move_to=None, owner="team-z", loc=20),
            ],
        }

        rich_graph_path = temp_dir / "rich_graph.json"
        rich_plan_path = temp_dir / "rich_plan.json"
        write_json_file(rich_graph_path, rich_graph)

        rc_r, out_r, err_r = run_cli(
            ["plan", "--graph", str(rich_graph_path), "--out", str(rich_plan_path)]
        )
        add_check(
            "rich_plan_exit_zero",
            rc_r == 0,
            "rc=%r stderr=%r" % (rc_r, decode_bytes(err_r)[:500]),
        )

        rich_plan = None
        if rich_plan_path.is_file():
            try:
                rich_plan = json.loads(rich_plan_path.read_text(encoding="utf-8"))
                add_check("rich_plan_valid_json", isinstance(rich_plan, dict), "not object")
            except Exception as exc:
                add_check("rich_plan_valid_json", False, str(exc))
        else:
            add_check("rich_plan_valid_json", False, "output missing")

        rich_expected_components = {
            "a": {"modules": {"a"}, "cyclic": False},
            "b": {"modules": {"b"}, "cyclic": False},
            "c": {"modules": {"c"}, "cyclic": False},
            "s": {"modules": {"s"}, "cyclic": True},
            "x": {"modules": {"x", "y"}, "cyclic": True},
        }
        rich_expected_deps = {
            "move:a": ["compat:c"],
            "compat:a": ["move:a"],
            "verify:a": ["compat:a"],
            "move:b": [],
            "compat:b": ["move:b"],
            "verify:b": ["compat:b"],
            "move:c": [],
            "compat:c": ["move:c"],
            "verify:c": ["compat:c"],
            "move:s": [],
            "compat:s": ["move:s"],
            "verify:s": ["compat:s"],
            "move:x": [],
            "compat:x": ["move:x"],
            "verify:x": ["compat:x"],
            "repoint:v": ["compat:a", "compat:c", "compat:s"],
            "repoint:w": ["compat:a", "compat:x"],
            "cleanup-shims": [
                "verify:a",
                "verify:b",
                "verify:c",
                "verify:s",
                "verify:x",
                "repoint:v",
                "repoint:w",
            ],
        }
        rich_component_owners = {
            "a": "team-a",
            "b": "team-b",
            "c": "team-c",
            "s": "team-s",
            "x": "architecture-team",
        }
        rich_expected_moves = {
            "move:a": [("a", "pkg.a")],
            "move:b": [("b", "pkg.b")],
            "move:c": [("c", "pkg.c")],
            "move:s": [("s", "pkg.s")],
            "move:x": [("x", "pkg.x"), ("y", "pkg.y")],
        }

        if rich_plan is not None:
            try:
                check_full_plan(
                    "rich",
                    rich_plan,
                    "rich",
                    rich_expected_components,
                    rich_expected_deps,
                    rich_component_owners,
                    rich_expected_moves,
                    ["v", "w"],
                    10,
                )
            except Exception as exc:
                add_check("rich_plan_checks_exception", False, str(exc))

            rc_rv, out_rv, err_rv = run_cli(
                ["validate", "--plan", str(rich_plan_path)]
            )
            add_check(
                "validate_rich_plan",
                rc_rv == 0 and decode_bytes(out_rv).strip() == "VALID",
                "rc=%r stdout=%r stderr=%r"
                % (rc_rv, decode_bytes(out_rv)[:200], decode_bytes(err_rv)[:300]),
            )
        else:
            add_check("validate_rich_plan", False, "rich plan unavailable")

    return 0 if not FAILURES else 1


if __name__ == "__main__":
    exit_code = 1
    try:
        exit_code = main()
    except Exception as exc:
        add_check("check_script_unhandled_exception", False, str(exc))
        exit_code = 1

    result = {
        "pass": len(FAILURES) == 0,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.exit(0 if exit_code == 0 and not FAILURES else 1)
