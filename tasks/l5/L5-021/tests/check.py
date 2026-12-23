import sys
import os
import json
import copy
import subprocess
import tempfile
import importlib

sys.dont_write_bytecode = True

checks = []
failures = []
WORKSPACE = None
ROUTE_TASKS = None
IMPORT_ERROR = None
TMP_ROOT = None


def record_check(name, func):
    try:
        func()
        checks.append({"name": name, "pass": True})
    except Exception as exc:
        message = str(exc) if str(exc) else repr(exc)
        checks.append({"name": name, "pass": False})
        failures.append("{}: {}".format(name, message))


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def write_json(path, value):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False)


def make_env():
    env = os.environ.copy()
    env["PYTHONPATH"] = WORKSPACE
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_cli(args, timeout=30):
    command = [sys.executable, "-m", "agent_router.cli"] + list(args)
    return subprocess.run(
        command,
        cwd=WORKSPACE,
        env=make_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def parse_cli_json(proc):
    require(proc.returncode == 0,
            "CLI exit code was {}, expected 0; stderr={!r}".format(
                proc.returncode, proc.stderr.decode("utf-8", "replace")[:1000]))
    try:
        text = proc.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AssertionError("CLI stdout is not valid UTF-8: {}".format(exc))
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AssertionError("CLI stdout is not valid JSON: {}; stdout={!r}".format(
            exc, text[:1000]))
    require(isinstance(value, dict), "CLI JSON top level must be an object")
    return value


def oracle_route(agents, tasks):
    capacities = [a["max_tasks"] for a in agents]
    task_order = sorted(range(len(tasks)),
                        key=lambda i: (tasks[i]["priority"], i))
    assigned_with_index = []
    unassigned_with_index = []

    for task_index in task_order:
        task = tasks[task_index]

        hard_candidates = []
        for agent_index, agent in enumerate(agents):
            if agent["online"] is not True:
                continue
            if not set(task["required_skills"]).issubset(set(agent["skills"])):
                continue
            if not set(task["required_tools"]).issubset(set(agent["tools"])):
                continue
            if agent["cost_per_task"] > task["max_cost"]:
                continue
            if agent["latency_ms"] > task["max_latency_ms"]:
                continue
            hard_candidates.append(agent_index)

        if not hard_candidates:
            unassigned_with_index.append((
                task_index,
                {"task_id": task["id"], "reason": "no_capable_agent"}
            ))
            continue

        available = [i for i in hard_candidates if capacities[i] > 0]
        if not available:
            unassigned_with_index.append((
                task_index,
                {"task_id": task["id"], "reason": "capacity_exhausted"}
            ))
            continue

        chosen = min(
            available,
            key=lambda i: (
                agents[i]["cost_per_task"],
                agents[i]["latency_ms"],
                agents[i]["id"],
            ),
        )
        capacities[chosen] -= 1
        agent = agents[chosen]
        assigned_with_index.append((
            task_index,
            {
                "task_id": task["id"],
                "agent_id": agent["id"],
                "tools": list(task["required_tools"]),
                "estimated_cost": agent["cost_per_task"],
                "estimated_latency_ms": agent["latency_ms"],
            }
        ))

    assigned_with_index.sort(key=lambda pair: pair[0])
    unassigned_with_index.sort(key=lambda pair: pair[0])
    return {
        "assignments": [item for _, item in assigned_with_index],
        "unassigned": [item for _, item in unassigned_with_index],
    }


def assert_result_contract(result, agents, tasks):
    require(isinstance(result, dict), "route_tasks result must be a dict")
    require(set(result.keys()) == {"assignments", "unassigned"},
            "top-level keys must be exactly assignments and unassigned, got {}".format(
                sorted(result.keys())))
    require(isinstance(result["assignments"], list), "assignments must be a list")
    require(isinstance(result["unassigned"], list), "unassigned must be a list")

    expected = oracle_route(agents, tasks)

    actual_assignments = result["assignments"]
    expected_assignments = expected["assignments"]
    require(len(actual_assignments) == len(expected_assignments),
            "assignment count mismatch: got {}, expected {}".format(
                len(actual_assignments), len(expected_assignments)))

    assignment_fields = {
        "task_id", "agent_id", "tools", "estimated_cost", "estimated_latency_ms"
    }
    for index, (actual, exp) in enumerate(zip(actual_assignments,
                                              expected_assignments)):
        require(isinstance(actual, dict),
                "assignment[{}] must be an object".format(index))
        require(assignment_fields.issubset(set(actual.keys())),
                "assignment[{}] missing fields: {}".format(
                    index, sorted(assignment_fields - set(actual.keys()))))
        for field in assignment_fields:
            require(actual[field] == exp[field],
                    "assignment[{}].{} mismatch: got {!r}, expected {!r}".format(
                        index, field, actual[field], exp[field]))
        require(isinstance(actual["tools"], list),
                "assignment[{}].tools must be a list".format(index))

    actual_unassigned = result["unassigned"]
    expected_unassigned = expected["unassigned"]
    require(len(actual_unassigned) == len(expected_unassigned),
            "unassigned count mismatch: got {}, expected {}".format(
                len(actual_unassigned), len(expected_unassigned)))

    unassigned_fields = {"task_id", "reason"}
    for index, (actual, exp) in enumerate(zip(actual_unassigned,
                                              expected_unassigned)):
        require(isinstance(actual, dict),
                "unassigned[{}] must be an object".format(index))
        require(unassigned_fields.issubset(set(actual.keys())),
                "unassigned[{}] missing fields: {}".format(
                    index, sorted(unassigned_fields - set(actual.keys()))))
        for field in unassigned_fields:
            require(actual[field] == exp[field],
                    "unassigned[{}].{} mismatch: got {!r}, expected {!r}".format(
                        index, field, actual[field], exp[field]))


def get_route_tasks():
    require(ROUTE_TASKS is not None and callable(ROUTE_TASKS),
            "agent_router.route_tasks is not available: {}".format(IMPORT_ERROR))
    return ROUTE_TASKS


def fixture_capacity_and_sorting():
    agents = [
        {
            "id": "a1", "skills": ["sql"], "tools": ["db"],
            "cost_per_task": 4, "latency_ms": 1000,
            "max_tasks": 1, "online": True,
        },
        {
            "id": "a2", "skills": ["sql"], "tools": ["db"],
            "cost_per_task": 3, "latency_ms": 2000,
            "max_tasks": 1, "online": True,
        },
        {
            "id": "a3", "skills": ["sql"], "tools": ["db"],
            "cost_per_task": 5, "latency_ms": 500,
            "max_tasks": 2, "online": False,
        },
    ]
    tasks = [
        {
            "id": "t1", "required_skills": ["sql"], "required_tools": ["db"],
            "priority": 1, "max_cost": 10, "max_latency_ms": 3000,
        },
        {
            "id": "t2", "required_skills": ["sql"], "required_tools": ["db"],
            "priority": 2, "max_cost": 10, "max_latency_ms": 3000,
        },
        {
            "id": "t3", "required_skills": ["sql"], "required_tools": ["db"],
            "priority": 3, "max_cost": 10, "max_latency_ms": 3000,
        },
    ]
    return agents, tasks


def fixture_hard_constraints():
    agents = [
        {
            "id": "missing_skill_agent", "skills": [], "tools": ["unused"],
            "cost_per_task": 1, "latency_ms": 10,
            "max_tasks": 1, "online": True,
        },
        {
            "id": "missing_tool_agent", "skills": [], "tools": [],
            "cost_per_task": 1, "latency_ms": 10,
            "max_tasks": 1, "online": True,
        },
        {
            "id": "overcost_agent", "skills": ["cost"], "tools": [],
            "cost_per_task": 11, "latency_ms": 10,
            "max_tasks": 1, "online": True,
        },
        {
            "id": "overlatency_agent", "skills": ["lat"], "tools": [],
            "cost_per_task": 1, "latency_ms": 101,
            "max_tasks": 1, "online": True,
        },
        {
            "id": "offline_agent", "skills": ["off"], "tools": [],
            "cost_per_task": 1, "latency_ms": 10,
            "max_tasks": 1, "online": False,
        },
        {
            "id": "capacity_agent", "skills": ["cap"], "tools": [],
            "cost_per_task": 1, "latency_ms": 10,
            "max_tasks": 0, "online": True,
        },
    ]
    tasks = [
        {
            "id": "missing_skill", "required_skills": ["no_such_skill"],
            "required_tools": [], "priority": 1,
            "max_cost": 10, "max_latency_ms": 100,
        },
        {
            "id": "missing_tool", "required_skills": [],
            "required_tools": ["no_such_tool"], "priority": 2,
            "max_cost": 10, "max_latency_ms": 100,
        },
        {
            "id": "over_cost", "required_skills": ["cost"],
            "required_tools": [], "priority": 3,
            "max_cost": 10, "max_latency_ms": 100,
        },
        {
            "id": "over_latency", "required_skills": ["lat"],
            "required_tools": [], "priority": 4,
            "max_cost": 10, "max_latency_ms": 100,
        },
        {
            "id": "offline", "required_skills": ["off"],
            "required_tools": [], "priority": 5,
            "max_cost": 10, "max_latency_ms": 100,
        },
        {
            "id": "capacity_zero", "required_skills": ["cap"],
            "required_tools": [], "priority": 6,
            "max_cost": 10, "max_latency_ms": 100,
        },
    ]
    return agents, tasks


def fixture_tie_break():
    agents = [
        {
            "id": "z", "skills": ["s"], "tools": ["t"],
            "cost_per_task": 5, "latency_ms": 100,
            "max_tasks": 1, "online": True,
        },
        {
            "id": "y", "skills": ["s"], "tools": ["t"],
            "cost_per_task": 5, "latency_ms": 50,
            "max_tasks": 1, "online": True,
        },
        {
            "id": "a", "skills": ["s"], "tools": ["t"],
            "cost_per_task": 5, "latency_ms": 100,
            "max_tasks": 1, "online": True,
        },
        {
            "id": "c", "skills": ["s"], "tools": ["t"],
            "cost_per_task": 4, "latency_ms": 500,
            "max_tasks": 1, "online": True,
        },
    ]
    tasks = []
    for i in range(1, 5):
        tasks.append({
            "id": "t{}".format(i),
            "required_skills": ["s"],
            "required_tools": ["t"],
            "priority": 1,
            "max_cost": 10,
            "max_latency_ms": 1000,
        })
    return agents, tasks


def fixture_priority_stability_and_order():
    agent = {
        "id": "only", "skills": ["s"], "tools": ["t"],
        "cost_per_task": 1, "latency_ms": 10,
        "max_tasks": 1, "online": True,
    }
    agents = [agent]
    tasks = [
        {
            "id": "index0_priority2", "required_skills": ["s"],
            "required_tools": ["t"], "priority": 2,
            "max_cost": 10, "max_latency_ms": 100,
        },
        {
            "id": "index1_priority1", "required_skills": ["s"],
            "required_tools": ["t"], "priority": 1,
            "max_cost": 10, "max_latency_ms": 100,
        },
        {
            "id": "index2_priority1", "required_skills": ["s"],
            "required_tools": ["t"], "priority": 1,
            "max_cost": 10, "max_latency_ms": 100,
        },
        {
            "id": "index3_impossible", "required_skills": ["other"],
            "required_tools": ["t"], "priority": 3,
            "max_cost": 10, "max_latency_ms": 100,
        },
    ]
    return agents, tasks


def fixture_assignment_input_order():
    agents = [{
        "id": "a", "skills": ["s"], "tools": ["t"],
        "cost_per_task": 1, "latency_ms": 10,
        "max_tasks": 2, "online": True,
    }]
    tasks = [
        {
            "id": "first_input_low_priority",
            "required_skills": ["s"], "required_tools": ["t"],
            "priority": 2, "max_cost": 10, "max_latency_ms": 100,
        },
        {
            "id": "second_input_high_priority",
            "required_skills": ["s"], "required_tools": ["t"],
            "priority": 1, "max_cost": 10, "max_latency_ms": 100,
        },
    ]
    return agents, tasks


def fixture_capacity_two():
    agents = [{
        "id": "cap2", "skills": ["s"], "tools": ["t"],
        "cost_per_task": 2, "latency_ms": 20,
        "max_tasks": 2, "online": True,
    }]
    tasks = []
    for i in range(1, 4):
        tasks.append({
            "id": "t{}".format(i),
            "required_skills": ["s"],
            "required_tools": ["t"],
            "priority": i,
            "max_cost": 10,
            "max_latency_ms": 100,
        })
    return agents, tasks


def fixture_boundaries():
    agents = [{
        "id": "boundary", "skills": ["s1", "s2", "extra"],
        "tools": ["t1", "t2", "extra_tool"],
        "cost_per_task": 5, "latency_ms": 100,
        "max_tasks": 2, "online": True,
    }]
    tasks = [
        {
            "id": "equal_boundaries",
            "required_skills": ["s1", "s2"],
            "required_tools": ["t1", "t2"],
            "priority": 1, "max_cost": 5, "max_latency_ms": 100,
        },
        {
            "id": "latency_one_too_low",
            "required_skills": ["s1", "s2"],
            "required_tools": ["t1", "t2"],
            "priority": 2, "max_cost": 5, "max_latency_ms": 99,
        },
    ]
    return agents, tasks


def main():
    global WORKSPACE, ROUTE_TASKS, IMPORT_ERROR, TMP_ROOT

    if len(sys.argv) != 2:
        checks.append({"name": "command_line_usage", "pass": False})
        failures.append(
            "command_line_usage: expected exactly one argument: <workspace_dir>")
        print(json.dumps({"pass": False, "checks": checks, "failures": failures},
                         ensure_ascii=False))
        return 1

    WORKSPACE = os.path.abspath(sys.argv[1])
    if not os.path.isdir(WORKSPACE):
        checks.append({"name": "workspace_exists", "pass": False})
        failures.append("workspace_exists: directory does not exist: {}".format(
            WORKSPACE))
        print(json.dumps({"pass": False, "checks": checks, "failures": failures},
                         ensure_ascii=False))
        return 1

    with tempfile.TemporaryDirectory(prefix="agent_router_check_") as tmp:
        TMP_ROOT = tmp

        def check_delivery_files():
            required_files = [
                os.path.join(WORKSPACE, "agent_router", "__init__.py"),
                os.path.join(WORKSPACE, "agent_router", "cli.py"),
                os.path.join(WORKSPACE, "tests", "test_router.py"),
                os.path.join(WORKSPACE, "README.md"),
            ]
            missing = [p for p in required_files if not os.path.isfile(p)]
            require(not missing, "missing required delivery files: {}".format(missing))
            require(os.path.getsize(os.path.join(
                WORKSPACE, "tests", "test_router.py")) > 0,
                "tests/test_router.py must not be empty")

            readme_path = os.path.join(WORKSPACE, "README.md")
            with open(readme_path, "r", encoding="utf-8") as fh:
                readme = fh.read()
            require(readme.strip(), "README.md must contain usage instructions")
            require("agent_router.cli" in readme and "plan" in readme,
                    "README.md should document the agent_router.cli plan usage")

        record_check("delivery_files", check_delivery_files)

        def check_package_import():
            global ROUTE_TASKS, IMPORT_ERROR
            if WORKSPACE not in sys.path:
                sys.path.insert(0, WORKSPACE)
            importlib.invalidate_caches()
            try:
                package = importlib.import_module("agent_router")
                route = getattr(package, "route_tasks", None)
                require(callable(route),
                        "agent_router must export callable route_tasks")
                ROUTE_TASKS = route
            except Exception as exc:
                IMPORT_ERROR = "{}: {}".format(type(exc).__name__, exc)
                raise AssertionError(
                    "failed to import agent_router.route_tasks: {}".format(
                        IMPORT_ERROR))

        record_check("package_import_route_tasks", check_package_import)

        def check_fixture_a():
            route = get_route_tasks()
            agents, tasks = fixture_capacity_and_sorting()
            result = route(agents, tasks)
            assert_result_contract(result, agents, tasks)

        record_check("hidden_case_a_capacity_and_sorting", check_fixture_a)

        def check_fixture_b():
            route = get_route_tasks()
            agents, tasks = fixture_hard_constraints()
            result = route(agents, tasks)
            assert_result_contract(result, agents, tasks)

        record_check("hidden_case_b_hard_constraints_and_reasons",
                     check_fixture_b)

        def check_tie_break():
            route = get_route_tasks()
            agents, tasks = fixture_tie_break()
            result = route(agents, tasks)
            assert_result_contract(result, agents, tasks)

        record_check("tie_break_cost_latency_id", check_tie_break)

        def check_priority_and_unassigned_order():
            route = get_route_tasks()
            agents, tasks = fixture_priority_stability_and_order()
            result = route(agents, tasks)
            assert_result_contract(result, agents, tasks)

        record_check("priority_sort_stability_and_unassigned_input_order",
                     check_priority_and_unassigned_order)

        def check_assignment_input_order():
            route = get_route_tasks()
            agents, tasks = fixture_assignment_input_order()
            result = route(agents, tasks)
            assert_result_contract(result, agents, tasks)

        record_check("assignments_preserve_task_input_order",
                     check_assignment_input_order)

        def check_capacity_two():
            route = get_route_tasks()
            agents, tasks = fixture_capacity_two()
            result = route(agents, tasks)
            assert_result_contract(result, agents, tasks)

        record_check("max_tasks_two_no_oversell", check_capacity_two)

        def check_boundaries():
            route = get_route_tasks()
            agents, tasks = fixture_boundaries()
            result = route(agents, tasks)
            assert_result_contract(result, agents, tasks)

        record_check("inclusive_cost_latency_boundaries_and_subset_matching",
                     check_boundaries)

        def check_repeatability_and_immutability():
            route = get_route_tasks()
            agents, tasks = fixture_capacity_and_sorting()
            agents_snapshot = copy.deepcopy(agents)
            tasks_snapshot = copy.deepcopy(tasks)

            first = route(agents, tasks)
            second = route(agents, tasks)

            require(first == second,
                    "two route_tasks calls returned different results")
            require(agents == agents_snapshot,
                    "route_tasks modified the agents input")
            require(tasks == tasks_snapshot,
                    "route_tasks modified the tasks input")

            assert_result_contract(first, agents, tasks)

            require(len(first["assignments"]) > 0,
                    "fixture should contain assignments")
            first_assignment = first["assignments"][0]
            task_by_id = {t["id"]: t for t in tasks}
            source_task = task_by_id[first_assignment["task_id"]]
            require(first_assignment["tools"] is not source_task["required_tools"],
                    "assignment tools must be a copy, not the input list")
            first_assignment["tools"].append("__mutated__")
            require(source_task["required_tools"] == tasks_snapshot[
                next(i for i, t in enumerate(tasks)
                     if t["id"] == source_task["id"])]["required_tools"],
                "mutating output tools affected the input task")

            third = route(agents, tasks)
            require(third == second,
                    "previous output mutation affected a later route_tasks call")
            require(agents == agents_snapshot and tasks == tasks_snapshot,
                    "inputs changed after output mutation check")

        record_check("repeatability_and_deep_input_immutability",
                     check_repeatability_and_immutability)

        def check_cli_success():
            proc = run_cli([
                "plan",
                "--agents", "data/agents.json",
                "--tasks", "data/tasks.json",
            ])
            parsed = parse_cli_json(proc)
            require(set(parsed.keys()) == {"assignments", "unassigned"},
                    "CLI top-level keys must be exactly assignments and unassigned")

            with open(os.path.join(WORKSPACE, "data", "agents.json"),
                      "r", encoding="utf-8") as fh:
                agents = json.load(fh)
            with open(os.path.join(WORKSPACE, "data", "tasks.json"),
                      "r", encoding="utf-8") as fh:
                tasks = json.load(fh)
            assert_result_contract(parsed, agents, tasks)

        record_check("cli_plan_workspace_data", check_cli_success)

        def check_cli_repeated_bytes():
            args = [
                "plan",
                "--agents", "data/agents.json",
                "--tasks", "data/tasks.json",
            ]
            first = run_cli(args)
            second = run_cli(args)
            require(first.returncode == 0,
                    "first repeated CLI run failed with code {}; stderr={}".format(
                        first.returncode,
                        first.stderr.decode("utf-8", "replace")[:1000]))
            require(second.returncode == 0,
                    "second repeated CLI run failed with code {}; stderr={}".format(
                        second.returncode,
                        second.stderr.decode("utf-8", "replace")[:1000]))
            require(first.stdout == second.stdout,
                    "repeated CLI runs produced different stdout bytes")

        record_check("cli_repeated_output_byte_identical",
                     check_cli_repeated_bytes)

        def check_cli_custom_fixture():
            agents, tasks = fixture_capacity_and_sorting()
            agents_path = os.path.join(TMP_ROOT, "agents_a.json")
            tasks_path = os.path.join(TMP_ROOT, "tasks_a.json")
            write_json(agents_path, agents)
            write_json(tasks_path, tasks)

            proc = run_cli([
                "plan",
                "--agents", agents_path,
                "--tasks", tasks_path,
            ])
            parsed = parse_cli_json(proc)
            assert_result_contract(parsed, agents, tasks)

        record_check("cli_custom_fixture_and_exit_zero",
                     check_cli_custom_fixture)

        def require_cli_error(args, label):
            proc = run_cli(args)
            require(proc.returncode == 2,
                    "{}: exit code was {}, expected 2; stderr={!r}".format(
                        label, proc.returncode,
                        proc.stderr.decode("utf-8", "replace")[:1000]))
            require(proc.stdout == b"",
                    "{}: failure must not write to stdout; got {!r}".format(
                        label, proc.stdout[:500]))
            stderr_text = proc.stderr.decode("utf-8", "replace").strip()
            require(stderr_text,
                    "{}: stderr must contain an error explanation".format(label))

        def check_cli_missing_arguments():
            require_cli_error([], "no arguments")
            agents, tasks = fixture_capacity_and_sorting()
            agents_path = os.path.join(TMP_ROOT, "agents_missing_args.json")
            write_json(agents_path, agents)
            require_cli_error(
                ["plan", "--agents", agents_path],
                "missing --tasks argument",
            )

        record_check("cli_missing_arguments_exit_2", check_cli_missing_arguments)

        def check_cli_nonexistent_file():
            agents, tasks = fixture_capacity_and_sorting()
            agents_path = os.path.join(TMP_ROOT, "agents_for_missing.json")
            tasks_path = os.path.join(TMP_ROOT, "tasks_for_missing.json")
            write_json(agents_path, agents)
            write_json(tasks_path, tasks)

            missing_path = os.path.join(TMP_ROOT, "does_not_exist.json")
            require_cli_error(
                ["plan", "--agents", missing_path, "--tasks", tasks_path],
                "nonexistent agents file",
            )
            require_cli_error(
                ["plan", "--agents", agents_path, "--tasks", missing_path],
                "nonexistent tasks file",
            )

        record_check("cli_nonexistent_file_exit_2",
                     check_cli_nonexistent_file)

        def check_cli_non_json_file():
            agents, tasks = fixture_capacity_and_sorting()
            agents_path = os.path.join(TMP_ROOT, "agents_valid_for_bad.json")
            tasks_path = os.path.join(TMP_ROOT, "tasks_valid_for_bad.json")
            write_json(agents_path, agents)
            write_json(tasks_path, tasks)

            bad_agents_path = os.path.join(TMP_ROOT, "bad_agents.json")
            bad_tasks_path = os.path.join(TMP_ROOT, "bad_tasks.json")
            with open(bad_agents_path, "w", encoding="utf-8") as fh:
                fh.write("{not valid json")
            with open(bad_tasks_path, "w", encoding="utf-8") as fh:
                fh.write("this is not json")

            require_cli_error(
                ["plan", "--agents", bad_agents_path, "--tasks", tasks_path],
                "non-JSON agents file",
            )
            require_cli_error(
                ["plan", "--agents", agents_path, "--tasks", bad_tasks_path],
                "non-JSON tasks file",
            )

        record_check("cli_non_json_file_exit_2", check_cli_non_json_file)

        def check_pytest():
            basetemp = os.path.join(TMP_ROOT, "pytest_basetemp")
            os.makedirs(basetemp, exist_ok=True)
            env = make_env()
            env.pop("PYTEST_ADDOPTS", None)
            command = [
                sys.executable, "-m", "pytest", "-q",
                "-p", "no:cacheprovider",
                "--basetemp", basetemp,
                "tests",
            ]
            proc = subprocess.run(
                command,
                cwd=WORKSPACE,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=180,
            )
            output = (proc.stdout + b"\n" + proc.stderr).decode(
                "utf-8", "replace")
            require(proc.returncode == 0,
                    "pytest -q tests failed with exit code {}: {}".format(
                        proc.returncode, output[-2000:]))

        record_check("pytest_tests", check_pytest)

    passed = all(item["pass"] for item in checks) and not failures
    payload = {
        "pass": passed,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:
        checks.append({"name": "check_script_internal", "pass": False})
        failures.append("check_script_internal: {}: {}".format(
            type(exc).__name__, exc))
        print(json.dumps(
            {"pass": False, "checks": checks, "failures": failures},
            ensure_ascii=False, separators=(",", ":")))
        exit_code = 1
    sys.exit(exit_code)
