import sys
import os
import json
import copy
import heapq
import subprocess
import tempfile
from pathlib import Path

CHECKS = []
FAILURES = []
WORKSPACE = None
ENV = None


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as e:
        msg = str(e).replace("\n", " ").strip()
        if len(msg) > 1000:
            msg = msg[:1000] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(e).__name__}")


def run_module(args, timeout=30):
    cmd = [sys.executable, "-m", "release_decomposer"] + [str(a) for a in args]
    return subprocess.run(
        cmd,
        cwd=str(WORKSPACE),
        env=ENV,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def write_json(path, obj):
    path = Path(path)
    path.write_text(
        json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def single_brief():
    return {
        "release": "rel-single",
        "components": [
            {
                "name": "solo",
                "owner": "dev-team",
                "changes": ["code"],
                "depends_on": [],
                "feature_flag": False,
            }
        ],
        "gates": [],
    }


def primary_brief():
    return {
        "release": "rel-primary",
        "components": [
            {
                "name": "api",
                "owner": "team-api",
                "changes": ["code"],
                "depends_on": [],
                "feature_flag": False,
            },
            {
                "name": "orders",
                "owner": "team-orders",
                "changes": ["code", "schema"],
                "depends_on": ["api"],
                "feature_flag": True,
            },
        ],
        "gates": ["security"],
    }


def complex_brief():
    return {
        "release": "rel-complex",
        "components": [
            {
                "name": "db",
                "owner": "team-data",
                "changes": ["schema", "config"],
                "depends_on": [],
                "feature_flag": False,
            },
            {
                "name": "svc",
                "owner": "team-app",
                "changes": ["code", "docs"],
                "depends_on": ["db"],
                "feature_flag": True,
            },
        ],
        "gates": ["security", "performance"],
    }


def expected_topological(tasks):
    by_id = {}
    for t in tasks:
        tid = t.get("id")
        require(isinstance(tid, str) and tid != "", "task id missing")
        require(tid not in by_id, f"duplicate task id {tid}")
        by_id[tid] = t

    indegree = {}
    dependents = {tid: set() for tid in by_id}

    for tid, task in by_id.items():
        deps = task.get("depends_on")
        require(isinstance(deps, list), f"{tid}: depends_on is not a list")
        dep_set = set(deps)
        for dep in dep_set:
            require(isinstance(dep, str) and dep != "", f"{tid}: invalid dependency")
            require(dep in by_id, f"{tid}: unknown dependency {dep}")
            dependents[dep].add(tid)
        indegree[tid] = len(dep_set)

    ready = [tid for tid, deg in indegree.items() if deg == 0]
    heapq.heapify(ready)
    order = []

    while ready:
        current = heapq.heappop(ready)
        order.append(current)
        for nxt in dependents[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)

    require(len(order) == len(tasks), "task dependency graph contains a cycle")
    return order


def expected_critical_path(tasks):
    order = expected_topological(tasks)
    by_id = {t["id"]: t for t in tasks}
    chains = {}

    for tid in order:
        deps = set(by_id[tid].get("depends_on", []))
        if not deps:
            chains[tid] = [tid]
            continue
        best = None
        for dep in deps:
            candidate = chains[dep] + [tid]
            if (
                best is None
                or len(candidate) > len(best)
                or (len(candidate) == len(best) and candidate < best)
            ):
                best = candidate
        chains[tid] = best

    overall = None
    for tid in order:
        candidate = chains[tid]
        if (
            overall is None
            or len(candidate) > len(overall)
            or (len(candidate) == len(overall) and candidate < overall)
        ):
            overall = candidate
    return overall


def expected_max_parallelism(tasks):
    order = expected_topological(tasks)
    by_id = {t["id"]: t for t in tasks}
    levels = {}

    for tid in order:
        deps = set(by_id[tid].get("depends_on", []))
        if not deps:
            levels[tid] = 0
        else:
            levels[tid] = 1 + max(levels[d] for d in deps)

    counts = {}
    for level in levels.values():
        counts[level] = counts.get(level, 0) + 1
    return max(counts.values()) if counts else 0


def assert_task_contract(plan, release):
    require(isinstance(plan, dict), "plan root is not an object")
    tasks = plan.get("tasks")
    require(isinstance(tasks, list), "plan.tasks is not an array")
    require(len(tasks) > 0, "plan.tasks is empty")

    ids = []
    for index, task in enumerate(tasks):
        require(isinstance(task, dict), f"task {index} is not an object")

        tid = task.get("id")
        require(isinstance(tid, str) and tid.strip() != "", f"task {index}: invalid id")
        ids.append(tid)

        kind = task.get("kind")
        require(isinstance(kind, str) and kind.strip() != "", f"{tid}: invalid kind")

        owner = task.get("owner")
        require(isinstance(owner, str) and owner.strip() != "", f"{tid}: invalid owner")

        depends_on = task.get("depends_on")
        require(isinstance(depends_on, list), f"{tid}: depends_on is not an array")
        require(
            all(isinstance(d, str) and d.strip() != "" for d in depends_on),
            f"{tid}: depends_on contains invalid entries",
        )

        title = task.get("title")
        require(isinstance(title, str) and title.strip() != "", f"{tid}: invalid title")

        for field in ("inputs", "outputs", "acceptance"):
            value = task.get(field)
            require(isinstance(value, list), f"{tid}: {field} is not an array")
            require(len(value) > 0, f"{tid}: {field} is empty")
            require(
                all(isinstance(x, str) and x.strip() != "" for x in value),
                f"{tid}: {field} contains non-string or empty entries",
            )

        if kind == "deploy":
            expected_output = f"release:{release}"
            require(
                expected_output in task["outputs"],
                f"{tid}: deploy outputs missing {expected_output}",
            )

    require(len(ids) == len(set(ids)), "duplicate task ids in plan")
    require(ids == sorted(ids), "tasks are not sorted by id ascending")

    return {t["id"]: t for t in tasks}


def assert_exact_dependencies(task_map, expected_dependencies):
    require(
        set(task_map.keys()) == set(expected_dependencies.keys()),
        f"task id set mismatch: actual={sorted(task_map.keys())}",
    )
    for tid, expected_deps in expected_dependencies.items():
        actual_deps = set(task_map[tid]["depends_on"])
        require(
            actual_deps == set(expected_deps),
            f"{tid}: depends_on mismatch, expected={sorted(set(expected_deps))}, "
            f"actual={sorted(actual_deps)}",
        )


def assert_kind_and_owner(task_map, expected_kind_owner):
    for tid, (kind, owner) in expected_kind_owner.items():
        require(tid in task_map, f"missing task {tid}")
        require(
            task_map[tid]["kind"] == kind,
            f"{tid}: kind expected {kind}, got {task_map[tid]['kind']}",
        )
        require(
            task_map[tid]["owner"] == owner,
            f"{tid}: owner expected {owner}, got {task_map[tid]['owner']}",
        )


def assert_topology_chain_summary(plan, tasks):
    order = expected_topological(tasks)
    require(
        plan.get("topological_order") == order,
        f"topological_order mismatch: expected={order}, got={plan.get('topological_order')}",
    )

    positions = {tid: i for i, tid in enumerate(order)}
    for task in tasks:
        tid = task["id"]
        for dep in set(task["depends_on"]):
            require(
                positions[dep] < positions[tid],
                f"dependency {dep} does not precede {tid}",
            )

    critical = expected_critical_path(tasks)
    require(
        plan.get("critical_path") == critical,
        f"critical_path mismatch: expected={critical}, got={plan.get('critical_path')}",
    )

    summary = plan.get("summary")
    require(isinstance(summary, dict), "summary is not an object")
    require(
        summary.get("task_count") == len(tasks),
        f"summary.task_count expected {len(tasks)}, got {summary.get('task_count')}",
    )

    max_parallelism = expected_max_parallelism(tasks)
    require(
        summary.get("max_parallelism") == max_parallelism,
        f"summary.max_parallelism expected {max_parallelism}, "
        f"got {summary.get('max_parallelism')}",
    )


def main(workspace, tmp_path):
    global WORKSPACE, ENV
    WORKSPACE = workspace
    ENV = os.environ.copy()
    ENV["PYTHONPATH"] = str(workspace)
    ENV["PYTHONDONTWRITEBYTECODE"] = "1"

    primary_plan = None
    primary_plan_path = None

    case_path = tmp_path / "case.json"
    primary_out = tmp_path / "plan.json"
    write_json(case_path, primary_brief())
    primary_plan_path = primary_out

    def check_importable():
        proc = subprocess.run(
            [sys.executable, "-c", "import release_decomposer"],
            cwd=str(workspace),
            env=ENV,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        require(
            proc.returncode == 0,
            f"import failed rc={proc.returncode}, stderr={proc.stderr.strip()}",
        )

    run_check("package_importable", check_importable)

    def check_primary_cli():
        nonlocal primary_plan
        proc = run_module(["plan", "--brief", case_path, "--out", primary_out])
        require(
            proc.returncode == 0,
            f"plan failed rc={proc.returncode}, stderr={proc.stderr.strip()}",
        )
        require(primary_out.is_file(), "plan output file was not created")
        try:
            primary_plan = json.loads(primary_out.read_text(encoding="utf-8"))
        except Exception as e:
            raise RuntimeError(f"plan output is not valid JSON: {e}")
        require(isinstance(primary_plan, dict), "plan JSON root is not an object")

    run_check("primary_plan_exit_and_json", check_primary_cli)

    def check_primary_task_contract():
        require(primary_plan is not None, "primary plan unavailable")
        task_map = assert_task_contract(primary_plan, "rel-primary")
        expected_ids = {
            "impl-api",
            "verify-api",
            "rollback-api",
            "deploy-api",
            "impl-orders",
            "verify-orders",
            "rollback-orders",
            "migrate-orders",
            "canary-orders",
            "deploy-orders",
            "gate-security",
        }
        require(len(task_map) == 11, f"expected 11 tasks, got {len(task_map)}")
        require(
            set(task_map.keys()) == expected_ids,
            f"task ids mismatch: actual={sorted(task_map.keys())}",
        )

        expected_kind_owner = {
            "impl-api": ("implement", "team-api"),
            "verify-api": ("verify", "qa"),
            "rollback-api": ("rollback", "sre"),
            "deploy-api": ("deploy", "release"),
            "impl-orders": ("implement", "team-orders"),
            "verify-orders": ("verify", "qa"),
            "rollback-orders": ("rollback", "sre"),
            "migrate-orders": ("migrate", "dba"),
            "canary-orders": ("canary", "sre"),
            "deploy-orders": ("deploy", "release"),
            "gate-security": ("gate", "security"),
        }
        assert_kind_and_owner(task_map, expected_kind_owner)

    run_check("primary_task_contract_and_ids", check_primary_task_contract)

    def check_primary_dependencies():
        require(primary_plan is not None, "primary plan unavailable")
        tasks = primary_plan.get("tasks")
        require(isinstance(tasks, list), "primary tasks unavailable")
        task_map = {t["id"]: t for t in tasks if isinstance(t, dict) and "id" in t}

        expected_dependencies = {
            "impl-api": [],
            "verify-api": ["impl-api"],
            "rollback-api": ["impl-api"],
            "deploy-api": ["verify-api", "rollback-api", "gate-security"],
            "impl-orders": [],
            "verify-orders": ["impl-orders"],
            "rollback-orders": ["impl-orders"],
            "migrate-orders": ["verify-orders", "gate-security"],
            "canary-orders": [
                "verify-orders",
                "rollback-orders",
                "migrate-orders",
                "gate-security",
            ],
            "deploy-orders": [
                "verify-orders",
                "rollback-orders",
                "gate-security",
                "deploy-api",
                "migrate-orders",
                "canary-orders",
            ],
            "gate-security": ["verify-api", "verify-orders"],
        }
        assert_exact_dependencies(task_map, expected_dependencies)

    run_check("primary_dependency_semantics", check_primary_dependencies)

    def check_primary_topology_critical_summary():
        require(primary_plan is not None, "primary plan unavailable")
        tasks = primary_plan.get("tasks")
        require(isinstance(tasks, list), "primary tasks unavailable")
        assert_topology_chain_summary(primary_plan, tasks)

    run_check(
        "primary_topological_order_critical_path_summary",
        check_primary_topology_critical_summary,
    )

    def check_determinism():
        repeat_out = tmp_path / "plan-repeat.json"
        proc = run_module(["plan", "--brief", case_path, "--out", repeat_out])
        require(
            proc.returncode == 0,
            f"repeat plan failed rc={proc.returncode}, stderr={proc.stderr.strip()}",
        )
        require(primary_out.is_file(), "first plan output missing")
        require(repeat_out.is_file(), "repeat plan output missing")
        first_bytes = primary_out.read_bytes()
        second_bytes = repeat_out.read_bytes()
        require(
            first_bytes == second_bytes,
            "repeated runs produced different bytes for identical input",
        )

    run_check("deterministic_output_bytes", check_determinism)

    def check_complex_graph():
        brief_path = tmp_path / "complex.json"
        out_path = tmp_path / "complex-plan.json"
        write_json(brief_path, complex_brief())
        proc = run_module(["plan", "--brief", brief_path, "--out", out_path])
        require(
            proc.returncode == 0,
            f"complex plan failed rc={proc.returncode}, stderr={proc.stderr.strip()}",
        )
        require(out_path.is_file(), "complex plan output missing")
        plan = json.loads(out_path.read_text(encoding="utf-8"))
        task_map = assert_task_contract(plan, "rel-complex")

        expected_dependencies = {
            "impl-db": [],
            "verify-db": ["impl-db"],
            "rollback-db": ["impl-db"],
            "migrate-db": ["verify-db", "gate-security", "gate-performance"],
            "deploy-db": [
                "verify-db",
                "rollback-db",
                "migrate-db",
                "gate-security",
                "gate-performance",
            ],
            "impl-svc": [],
            "verify-svc": ["impl-svc"],
            "rollback-svc": ["impl-svc"],
            "canary-svc": [
                "verify-svc",
                "rollback-svc",
                "gate-security",
                "gate-performance",
            ],
            "deploy-svc": [
                "verify-svc",
                "rollback-svc",
                "canary-svc",
                "deploy-db",
                "gate-security",
                "gate-performance",
            ],
            "gate-security": ["verify-db", "verify-svc"],
            "gate-performance": ["verify-db", "verify-svc"],
        }
        require(len(task_map) == 12, f"expected 12 complex tasks, got {len(task_map)}")
        assert_exact_dependencies(task_map, expected_dependencies)

        expected_kind_owner = {
            "impl-db": ("implement", "team-data"),
            "verify-db": ("verify", "qa"),
            "rollback-db": ("rollback", "sre"),
            "migrate-db": ("migrate", "dba"),
            "deploy-db": ("deploy", "release"),
            "impl-svc": ("implement", "team-app"),
            "verify-svc": ("verify", "qa"),
            "rollback-svc": ("rollback", "sre"),
            "canary-svc": ("canary", "sre"),
            "deploy-svc": ("deploy", "release"),
            "gate-security": ("gate", "security"),
            "gate-performance": ("gate", "performance"),
        }
        assert_kind_and_owner(task_map, expected_kind_owner)
        assert_topology_chain_summary(plan, plan["tasks"])

    run_check("complex_all_rules_two_gates", check_complex_graph)

    def check_empty_gates_allowed():
        brief = single_brief()
        brief["components"][0]["changes"] = ["docs"]
        brief["gates"] = []
        brief_path = tmp_path / "empty-gates.json"
        out_path = tmp_path / "empty-gates-plan.json"
        write_json(brief_path, brief)
        proc = run_module(["plan", "--brief", brief_path, "--out", out_path])
        require(
            proc.returncode == 0,
            f"empty gates plan failed rc={proc.returncode}, stderr={proc.stderr.strip()}",
        )
        require(out_path.is_file(), "empty gates output missing")
        plan = json.loads(out_path.read_text(encoding="utf-8"))
        task_map = assert_task_contract(plan, "rel-single")
        expected_dependencies = {
            "impl-solo": [],
            "verify-solo": ["impl-solo"],
            "rollback-solo": ["impl-solo"],
            "deploy-solo": ["verify-solo", "rollback-solo"],
        }
        require(len(task_map) == 4, f"expected 4 tasks without gates, got {len(task_map)}")
        assert_exact_dependencies(task_map, expected_dependencies)
        assert_topology_chain_summary(plan, plan["tasks"])

    run_check("empty_gates_and_docs_change", check_empty_gates_allowed)

    invalid_brief_cases = []

    brief = single_brief()
    brief["components"] = []
    invalid_brief_cases.append(("empty_components", brief))

    brief = single_brief()
    brief["release"] = ""
    invalid_brief_cases.append(("empty_release", brief))

    brief = single_brief()
    brief["components"][0]["changes"] = []
    invalid_brief_cases.append(("empty_changes", brief))

    brief = single_brief()
    brief["components"][0]["changes"] = ["code", "network"]
    invalid_brief_cases.append(("unknown_change", brief))

    brief = single_brief()
    brief["gates"] = ["compliance"]
    invalid_brief_cases.append(("unknown_gate", brief))

    brief = single_brief()
    duplicate = copy.deepcopy(brief["components"][0])
    brief["components"].append(duplicate)
    invalid_brief_cases.append(("duplicate_component_name", brief))

    brief = single_brief()
    brief["components"][0]["feature_flag"] = "yes"
    invalid_brief_cases.append(("non_boolean_feature_flag", brief))

    for case_name, invalid_brief in invalid_brief_cases:
        def make_check(case_name=case_name, invalid_brief=invalid_brief):
            brief_path = tmp_path / f"invalid-{case_name}.json"
            out_path = tmp_path / f"invalid-{case_name}-out.json"
            write_json(brief_path, invalid_brief)
            proc = run_module(["plan", "--brief", brief_path, "--out", out_path])
            require(
                proc.returncode == 2,
                f"expected exit 2, got {proc.returncode}, stderr={proc.stderr.strip()}",
            )
            stderr = proc.stderr.lstrip()
            require(
                stderr.startswith("INVALID_BRIEF:"),
                f"stderr must start with INVALID_BRIEF:, got {proc.stderr.strip()}",
            )
            require(not out_path.exists(), "output file was created on failure")

        run_check(f"invalid_brief_{case_name}", make_check)

    def check_unknown_dependency():
        brief = single_brief()
        brief["components"][0]["depends_on"] = ["does-not-exist"]
        brief_path = tmp_path / "unknown-dep.json"
        out_path = tmp_path / "unknown-dep-out.json"
        write_json(brief_path, brief)
        proc = run_module(["plan", "--brief", brief_path, "--out", out_path])
        require(
            proc.returncode == 2,
            f"expected exit 2, got {proc.returncode}, stderr={proc.stderr.strip()}",
        )
        require(
            "UNKNOWN_DEPENDENCY:" in proc.stderr,
            f"missing UNKNOWN_DEPENDENCY: in stderr: {proc.stderr.strip()}",
        )
        require(not out_path.exists(), "output file was created on unknown dependency")

    run_check("unknown_component_dependency", check_unknown_dependency)

    def check_component_cycle_and_no_overwrite():
        brief = {
            "release": "rel-cycle",
            "components": [
                {
                    "name": "A",
                    "owner": "team-a",
                    "changes": ["code"],
                    "depends_on": ["B"],
                    "feature_flag": False,
                },
                {
                    "name": "B",
                    "owner": "team-b",
                    "changes": ["code"],
                    "depends_on": ["A"],
                    "feature_flag": False,
                },
            ],
            "gates": [],
        }
        brief_path = tmp_path / "cycle.json"
        nonexistent_out = tmp_path / "cycle-new-out.json"
        write_json(brief_path, brief)

        proc = run_module(["plan", "--brief", brief_path, "--out", nonexistent_out])
        require(
            proc.returncode == 2,
            f"expected exit 2, got {proc.returncode}, stderr={proc.stderr.strip()}",
        )
        require(
            "DEPENDENCY_CYCLE:" in proc.stderr,
            f"missing DEPENDENCY_CYCLE: in stderr: {proc.stderr.strip()}",
        )
        require(not nonexistent_out.exists(), "output file created on cycle failure")

        sentinel = tmp_path / "cycle-existing-out.json"
        sentinel_bytes = b'{"sentinel":"must-not-change"}\n'
        sentinel.write_bytes(sentinel_bytes)
        proc2 = run_module(["plan", "--brief", brief_path, "--out", sentinel])
        require(
            proc2.returncode == 2,
            f"expected exit 2 on second cycle run, got {proc2.returncode}",
        )
        require(
            sentinel.read_bytes() == sentinel_bytes,
            "existing output file was modified on cycle failure",
        )

    run_check("component_cycle_exit_and_no_output_write", check_component_cycle_and_no_overwrite)

    def check_validate_valid():
        require(primary_plan_path is not None, "primary plan path unavailable")
        require(primary_plan_path.is_file(), "primary plan file unavailable")
        proc = run_module(["validate", "--plan", primary_plan_path])
        require(
            proc.returncode == 0,
            f"validate rejected valid plan rc={proc.returncode}, "
            f"stdout={proc.stdout.strip()}, stderr={proc.stderr.strip()}",
        )
        require(
            proc.stdout.strip() == "VALID",
            f"validate valid output must be VALID, got stdout={proc.stdout.strip()}",
        )

    run_check("validate_valid_plan", check_validate_valid)

    def validate_rejected(mutated_plan, tag):
        require(primary_plan is not None, "primary plan unavailable")
        bad_path = tmp_path / f"validate-{tag}.json"
        write_json(bad_path, mutated_plan)
        proc = run_module(["validate", "--plan", bad_path])
        require(
            proc.returncode != 0,
            f"validate accepted {tag} plan with exit 0",
        )
        combined = (proc.stdout + "\n" + proc.stderr).strip()
        require(combined != "", f"validate produced no error output for {tag}")

    def check_validate_missing_dependency():
        mutated = copy.deepcopy(primary_plan)
        task = next(t for t in mutated["tasks"] if t.get("depends_on"))
        task["depends_on"].append("missing-task-id")
        validate_rejected(mutated, "missing-dependency")

    run_check("validate_missing_dependency_rejected", check_validate_missing_dependency)

    def check_validate_duplicate_task_id():
        mutated = copy.deepcopy(primary_plan)
        tasks = mutated["tasks"]
        duplicate_target = max(tasks, key=lambda t: t["id"])
        tasks.append(copy.deepcopy(duplicate_target))
        validate_rejected(mutated, "duplicate-task-id")

    run_check("validate_duplicate_task_id_rejected", check_validate_duplicate_task_id)

    def check_validate_cycle():
        mutated = copy.deepcopy(primary_plan)
        task_map = {t["id"]: t for t in mutated["tasks"]}
        require("impl-api" in task_map and "verify-api" in task_map, "expected tasks missing")
        if "verify-api" not in task_map["impl-api"]["depends_on"]:
            task_map["impl-api"]["depends_on"].append("verify-api")
        validate_rejected(mutated, "dependency-cycle")

    run_check("validate_dependency_cycle_rejected", check_validate_cycle)

    def check_validate_illegal_kind():
        mutated = copy.deepcopy(primary_plan)
        mutated["tasks"][0]["kind"] = "definitely-not-a-valid-kind"
        validate_rejected(mutated, "illegal-kind")

    run_check("validate_illegal_kind_rejected", check_validate_illegal_kind)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
    else:
        workspace_arg = Path(sys.argv[1]).resolve()
        try:
            with tempfile.TemporaryDirectory(prefix="release_decomposer_check_") as tmpdir:
                main(workspace_arg, Path(tmpdir))
        except Exception as e:
            CHECKS.append({"name": "check_script_execution", "pass": False})
            FAILURES.append(f"check_script_execution: {type(e).__name__}: {e}")

    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {
        "pass": all_passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_passed else 1)
