import sys
import os
import json
import copy
import shutil
import tempfile
import subprocess
import collections
import re


def run_check_script():
    checks = []
    failures = []
    workspace = None
    tmp_root = None
    counter = 0

    def expect(condition, message):
        if not condition:
            raise AssertionError(message)

    def record(name, func):
        try:
            func()
        except Exception as exc:
            checks.append({"name": name, "pass": False})
            detail = str(exc)
            if detail:
                failures.append(name + ": " + detail)
            else:
                failures.append(name + ": " + type(exc).__name__)
        else:
            checks.append({"name": name, "pass": True})

    def safe_label(label):
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", label)[:80]

    def write_json(path, obj):
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2, sort_keys=False)

    def execute(mode, requirements_obj, tasks_obj, label):
        nonlocal counter
        counter += 1
        case_dir = os.path.join(tmp_root, "%03d_%s" % (counter, safe_label(label)))
        os.makedirs(case_dir, exist_ok=True)

        req_path = os.path.join(case_dir, "requirements.json")
        tasks_path = os.path.join(case_dir, "tasks.json")
        out_path = os.path.join(case_dir, "output.json")

        write_json(req_path, requirements_obj)
        write_json(tasks_path, tasks_obj)

        with open(req_path, "rb") as fh:
            req_before = fh.read()
        with open(tasks_path, "rb") as fh:
            tasks_before = fh.read()

        env = os.environ.copy()
        env["PYTHONPATH"] = workspace
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        cmd = [
            sys.executable,
            "-m",
            "traceability_planner",
            mode,
            "--requirements",
            req_path,
            "--tasks",
            tasks_path,
            "--out",
            out_path,
        ]

        returncode = None
        stdout = ""
        stderr = ""

        try:
            proc = subprocess.run(
                cmd,
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
            )
            returncode = proc.returncode
            stdout = proc.stdout or ""
            stderr = proc.stderr or ""
        except subprocess.TimeoutExpired:
            stderr = "TIMEOUT"
        except Exception as exc:
            stderr = "EXECUTION_ERROR: %s" % exc

        with open(req_path, "rb") as fh:
            req_after = fh.read()
        with open(tasks_path, "rb") as fh:
            tasks_after = fh.read()

        output_bytes = None
        if os.path.isfile(out_path):
            try:
                with open(out_path, "rb") as fh:
                    output_bytes = fh.read()
            except Exception:
                output_bytes = None

        return {
            "returncode": returncode,
            "stdout": stdout,
            "stderr": stderr,
            "out": out_path,
            "output_bytes": output_bytes,
            "inputs_unchanged": (
                req_before == req_after and tasks_before == tasks_after
            ),
        }

    def assert_success(run_result):
        expect(
            run_result["returncode"] == 0,
            "expected exit 0, got %r; stderr=%r"
            % (run_result["returncode"], run_result["stderr"][:500]),
        )
        expect(run_result["inputs_unchanged"], "input files were modified")
        expect(
            os.path.isfile(run_result["out"]),
            "expected output file was not created",
        )
        expect(
            run_result["output_bytes"] is not None,
            "output file could not be read",
        )

    def assert_error(run_result, code):
        expect(
            run_result["returncode"] == 2,
            "expected exit 2, got %r; stderr=%r"
            % (run_result["returncode"], run_result["stderr"][:500]),
        )
        stripped = run_result["stderr"].lstrip()
        expect(
            stripped.startswith(code + ":"),
            "stderr must start with %r, got %r"
            % (code + ":", run_result["stderr"][:500]),
        )
        expect(
            not os.path.exists(run_result["out"]),
            "failure must not create the output file",
        )
        expect(run_result["inputs_unchanged"], "input files were modified")

    def parse_output(run_result):
        expect(run_result["output_bytes"] is not None, "missing output bytes")
        return json.loads(run_result["output_bytes"].decode("utf-8"))

    def req_entry(data, rid):
        reqs = data.get("requirements")
        expect(isinstance(reqs, list), "report.requirements must be a list")
        found = [r for r in reqs if isinstance(r, dict) and r.get("id") == rid]
        expect(len(found) == 1, "requirement %s must occur exactly once" % rid)
        return found[0]

    def crit_entry(req_report, cid):
        criteria = req_report.get("criteria")
        expect(isinstance(criteria, list), "requirement.criteria must be a list")
        found = [c for c in criteria if isinstance(c, dict) and c.get("id") == cid]
        expect(
            len(found) == 1,
            "criterion %s must occur exactly once in requirement %s"
            % (cid, req_report.get("id")),
        )
        return found[0]

    def gate_state(gate):
        if isinstance(gate, str):
            return gate.lower()
        if not isinstance(gate, dict):
            return None
        for key in ("status", "state", "decision", "result", "gate_status"):
            value = gate.get(key)
            if isinstance(value, str) and value.lower() in ("ready", "blocked"):
                return value.lower()
        for key in ("ready", "is_ready"):
            value = gate.get(key)
            if isinstance(value, bool):
                return "ready" if value else "blocked"
        return None

    def gate_reasons(gate):
        expect(isinstance(gate, dict), "gate must be an object")
        expect("reasons" in gate, "gate.reasons is required")
        reasons = gate.get("reasons")
        expect(isinstance(reasons, list), "gate.reasons must be a list")
        return reasons

    def collect_node_ids(nodes):
        expect(isinstance(nodes, list), "task_graph.nodes must be a list")
        result = []
        for item in nodes:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, dict):
                value = None
                for key in ("id", "task", "task_id", "name"):
                    if isinstance(item.get(key), str):
                        value = item[key]
                        break
                expect(value is not None, "cannot determine node id from %r" % (item,))
                result.append(value)
            else:
                raise AssertionError("unsupported node representation: %r" % (item,))
        return result

    def all_strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, list):
            for item in value:
                for text in all_strings(item):
                    yield text
        elif isinstance(value, dict):
            for item in value.values():
                for text in all_strings(item):
                    yield text

    def edge_endpoint_pair(edge, known_task_ids):
        strings = list(all_strings(edge))
        found = set()
        for tid in known_task_ids:
            pattern = re.compile(
                r"(?<![A-Za-z0-9_])" + re.escape(tid) + r"(?![A-Za-z0-9_])"
            )
            if any(
                text == tid or pattern.search(text)
                for text in strings
            ):
                found.add(tid)
        expect(
            len(found) in (1, 2),
            "edge %r does not identify dependency endpoints" % (edge,),
        )
        found_list = sorted(found)
        if len(found_list) == 1:
            return (found_list[0], found_list[0])
        return (found_list[0], found_list[1])

    def assert_task_graph(data, expected_task_ids, expected_dep_pairs):
        graph = data.get("task_graph")
        expect(isinstance(graph, dict), "task_graph must be an object")
        expect("nodes" in graph and "edges" in graph, "task_graph needs nodes and edges")

        got_nodes = collect_node_ids(graph.get("nodes"))
        expect(
            sorted(got_nodes) == sorted(expected_task_ids),
            "task_graph nodes mismatch: got %r expected %r"
            % (got_nodes, expected_task_ids),
        )

        edges = graph.get("edges")
        expect(isinstance(edges, list), "task_graph.edges must be a list")
        got_pairs = [
            edge_endpoint_pair(edge, expected_task_ids) for edge in edges
        ]

        expected_counter = collections.Counter(
            tuple(sorted(pair)) for pair in expected_dep_pairs
        )
        got_counter = collections.Counter(got_pairs)
        expect(
            got_counter == expected_counter,
            "task_graph edges mismatch: got %r expected %r"
            % (got_pairs, expected_dep_pairs),
        )

    def contains_text(value, text):
        return any(text in item for item in all_strings(value))

    def contains_token(value, token):
        pattern = re.compile(
            r"(?<![A-Za-z0-9_])" + re.escape(token) + r"(?![A-Za-z0-9_])"
        )
        return any(pattern.search(item) for item in all_strings(value))

    def contains_criterion_reference(value, rid, cid, text):
        return (
            contains_text(value, "%s/%s" % (rid, cid))
            or contains_text(value, text)
            or contains_token(value, cid)
        )

    def normalize_cover_data(req_obj):
        req_map = {}
        for req in req_obj.get("requirements", []):
            criteria = {}
            for crit in req.get("criteria", []):
                criteria[crit["id"]] = crit["text"]
            req_map[req["id"]] = {
                "owner": req.get("owner"),
                "priority": req.get("priority"),
                "criteria": criteria,
            }
        return req_map

    def expected_repair_information(req_obj, tasks_obj):
        req_map = normalize_cover_data(req_obj)
        covered_refs = set()
        for task in tasks_obj.get("tasks", []):
            for cover in task.get("covers", []):
                rid = cover.get("requirement")
                for cid in cover.get("criteria", []):
                    covered_refs.add("%s/%s" % (rid, cid))

        uncovered = []
        repairs_by_req = collections.defaultdict(list)
        for rid, info in req_map.items():
            for cid, text in info["criteria"].items():
                ref = "%s/%s" % (rid, cid)
                if ref not in covered_refs:
                    repair_id = "repair:%s:%s" % (rid, cid)
                    uncovered.append((rid, cid, text, repair_id))
                    repairs_by_req[rid].append(repair_id)

        return req_map, uncovered, repairs_by_req

    def verify_topological_order(repairs, topo):
        expect(isinstance(topo, list), "topological_order must be a list")
        ids = [task.get("id") for task in repairs]
        expect(len(ids) == len(set(ids)), "repair task ids must be unique")
        id_set = set(ids)

        dependencies = {}
        for task in repairs:
            deps = task.get("depends_on")
            expect(isinstance(deps, list), "depends_on must be a list")
            for dep in deps:
                expect(
                    dep in id_set,
                    "generated task %r depends on unknown generated task %r"
                    % (task.get("id"), dep),
                )
            dependencies[task["id"]] = set(deps)

        remaining = set(id_set)
        done = set()
        expected_order = []

        while remaining:
            ready = [
                tid
                for tid in remaining
                if dependencies[tid].issubset(done)
            ]
            expect(bool(ready), "generated task dependency graph contains a cycle")
            chosen = min(ready)
            expected_order.append(chosen)
            remaining.remove(chosen)
            done.add(chosen)

        expect(
            topo == expected_order,
            "topological_order must choose the lexicographically smallest ready id; "
            "got %r expected %r" % (topo, expected_order),
        )

    def validate_repair_output(data, req_obj, tasks_obj):
        expect(isinstance(data, dict), "repair output must be a JSON object")
        expect("repairs" in data, "repair output needs repairs")
        expect("topological_order" in data, "repair output needs topological_order")
        expect("summary" in data, "repair output needs summary")

        repairs = data.get("repairs")
        expect(isinstance(repairs, list), "repairs must be a list")

        req_map, uncovered, repairs_by_req = expected_repair_information(
            req_obj, tasks_obj
        )

        expected_repair_ids = sorted(item[3] for item in uncovered)
        expected_review_ids = sorted(
            "review:%s" % rid for rid in repairs_by_req.keys()
        )
        expected_all_ids = sorted(expected_repair_ids + expected_review_ids)

        got_ids = [task.get("id") for task in repairs]
        expect(
            got_ids == sorted(got_ids),
            "repairs must be sorted by id, got %r" % (got_ids,),
        )
        expect(
            got_ids == expected_all_ids,
            "generated task ids mismatch: got %r expected %r"
            % (got_ids, expected_all_ids),
        )

        by_id = {}
        required_fields = {
            "id",
            "kind",
            "requirement",
            "criterion",
            "owner",
            "priority",
            "depends_on",
            "acceptance",
        }

        for task in repairs:
            expect(isinstance(task, dict), "repair task must be an object")
            missing = required_fields - set(task.keys())
            expect(
                not missing,
                "repair task %r missing fields %r"
                % (task.get("id"), sorted(missing)),
            )
            expect(
                task.get("priority") in ("must", "should", "could"),
                "generated task %r has invalid priority %r"
                % (task.get("id"), task.get("priority")),
            )
            expect(
                isinstance(task.get("depends_on"), list),
                "generated task %r depends_on must be a list" % task.get("id"),
            )
            acceptance = task.get("acceptance")
            expect(
                acceptance not in (None, "", [], {}),
                "generated task %r needs non-empty acceptance" % task.get("id"),
            )
            by_id[task["id"]] = task

        uncovered_lookup = {}
        for rid, cid, text, repair_id in uncovered:
            uncovered_lookup[repair_id] = (rid, cid, text)

        for repair_id in expected_repair_ids:
            task = by_id[repair_id]
            rid, cid, text = uncovered_lookup[repair_id]
            req_info = req_map[rid]

            expect(task.get("kind") == "repair", "%s kind must be repair" % repair_id)
            expect(
                task.get("requirement") == rid,
                "%s requirement mismatch" % repair_id,
            )
            expect(
                task.get("criterion") == cid,
                "%s criterion mismatch" % repair_id,
            )
            expect(
                task.get("owner") == req_info["owner"],
                "%s owner must inherit requirement owner" % repair_id,
            )
            expect(
                task.get("priority") == req_info["priority"],
                "%s priority must inherit requirement priority" % repair_id,
            )
            expect(
                task.get("depends_on") == [],
                "%s must have no predecessors" % repair_id,
            )
            expect(
                contains_text(task.get("acceptance"), text),
                "%s acceptance must reference criterion text %r" % (repair_id, text),
            )

        for rid, repair_ids in repairs_by_req.items():
            review_id = "review:%s" % rid
            task = by_id[review_id]
            req_info = req_map[rid]

            expect(task.get("kind") == "review", "%s kind must be review" % review_id)
            expect(
                task.get("requirement") == rid,
                "%s requirement mismatch" % review_id,
            )
            expect(
                task.get("criterion") is None,
                "%s criterion must be null" % review_id,
            )
            expect(task.get("owner") == "qa", "%s owner must be qa" % review_id)
            expect(
                set(task.get("depends_on", [])) == set(repair_ids),
                "%s must depend on all repair tasks for %s" % (review_id, rid),
            )

            review_acceptance = task.get("acceptance")
            for repair_id in repair_ids:
                _, cid, text = uncovered_lookup[repair_id]
                expect(
                    contains_criterion_reference(
                        review_acceptance, rid, cid, text
                    ),
                    "%s acceptance must require checking criterion %s/%s"
                    % (review_id, rid, cid),
                )

        verify_topological_order(repairs, data.get("topological_order"))

        summary = data.get("summary")
        expect(isinstance(summary, dict), "summary must be an object")
        expect(
            summary.get("repair_count") == len(expected_repair_ids),
            "summary.repair_count mismatch: got %r expected %r"
            % (summary.get("repair_count"), len(expected_repair_ids)),
        )
        expect(
            summary.get("review_count") == len(expected_review_ids),
            "summary.review_count mismatch: got %r expected %r"
            % (summary.get("review_count"), len(expected_review_ids)),
        )
        expect(
            summary.get("affected_requirement_count") == len(repairs_by_req),
            "summary.affected_requirement_count mismatch: got %r expected %r"
            % (
                summary.get("affected_requirement_count"),
                len(repairs_by_req),
            ),
        )

    try:
        if len(sys.argv) != 2:
            checks.append({"name": "command_line_arguments", "pass": False})
            failures.append(
                "command_line_arguments: usage: python3 check.py <workspace_dir>"
            )
            return {
                "pass": False,
                "checks": checks,
                "failures": failures,
            }

        workspace = os.path.abspath(sys.argv[1])
        if not os.path.isdir(workspace):
            checks.append({"name": "workspace_exists", "pass": False})
            failures.append("workspace_exists: workspace directory does not exist")
            return {
                "pass": False,
                "checks": checks,
                "failures": failures,
            }

        tmp_root = tempfile.mkdtemp(prefix="traceability_planner_check_")

        sample_req = {
            "requirements": [
                {
                    "id": "R1",
                    "title": "Requirement one",
                    "priority": "must",
                    "owner": "alice",
                    "criteria": [
                        {"id": "a", "text": "Criterion A text"},
                        {"id": "b", "text": "Criterion B text"},
                    ],
                },
                {
                    "id": "R2",
                    "title": "Requirement two",
                    "priority": "should",
                    "owner": "bob",
                    "criteria": [
                        {"id": "a", "text": "Criterion Gamma text"},
                    ],
                },
            ]
        }

        sample_tasks = {
            "tasks": [
                {
                    "id": "T1",
                    "title": "Task one",
                    "owner": "dev1",
                    "status": "done",
                    "depends_on": [],
                    "covers": [{"requirement": "R1", "criteria": ["a"]}],
                },
                {
                    "id": "T2",
                    "title": "Task two",
                    "owner": "dev2",
                    "status": "todo",
                    "depends_on": [],
                    "covers": [{"requirement": "R2", "criteria": ["a"]}],
                },
                {
                    "id": "T3",
                    "title": "Task three",
                    "owner": "dev3",
                    "status": "todo",
                    "depends_on": [],
                    "covers": [],
                },
            ]
        }

        sample_audit_run = execute(
            "audit", sample_req, sample_tasks, "sample_audit_first"
        )
        sample_audit_data_holder = [None]

        def sample_audit_cli_and_json():
            assert_success(sample_audit_run)
            sample_audit_data_holder[0] = parse_output(sample_audit_run)

        record("sample_audit_cli_and_json", sample_audit_cli_and_json)
        sample_audit_data = sample_audit_data_holder[0]

        def sample_audit_requirements_structure():
            expect(sample_audit_data is not None, "audit output unavailable")
            reqs = sample_audit_data.get("requirements")
            expect(isinstance(reqs, list), "requirements must be a list")
            expect(
                [r.get("id") for r in reqs] == ["R1", "R2"],
                "requirements must be sorted by id as R1,R2",
            )

            r1 = req_entry(sample_audit_data, "R1")
            r2 = req_entry(sample_audit_data, "R2")
            expect(r1.get("priority") == "must", "R1 priority mismatch")
            expect(r2.get("priority") == "should", "R2 priority mismatch")

            r1_criteria = r1.get("criteria")
            expect(isinstance(r1_criteria, list), "R1 criteria must be a list")
            expect(
                [c.get("id") for c in r1_criteria] == ["a", "b"],
                "R1 criteria must be sorted by criterion id",
            )
            c_a = crit_entry(r1, "a")
            c_b = crit_entry(r1, "b")
            expect(c_a.get("covered") is True, "R1/a must be covered")
            expect(c_a.get("covering_tasks") == ["T1"], "R1/a covering_tasks mismatch")
            expect(
                c_a.get("covered_by_done") is True,
                "R1/a covered_by_done must be true",
            )
            expect(c_b.get("covered") is False, "R1/b must not be covered")
            expect(c_b.get("covering_tasks") == [], "R1/b covering_tasks must be empty")
            expect(
                c_b.get("covered_by_done") is False,
                "R1/b covered_by_done must be false",
            )

            c2a = crit_entry(r2, "a")
            expect(c2a.get("covered") is True, "R2/a must be covered")
            expect(c2a.get("covering_tasks") == ["T2"], "R2/a covering_tasks mismatch")
            expect(
                c2a.get("covered_by_done") is False,
                "R2/a covered_by_done must be false for a todo task",
            )

            expect(r1.get("status") == "partial", "R1 status must be partial")
            expect(r2.get("status") == "covered", "R2 status must be covered")

        record("sample_audit_requirement_and_criterion_fields",
               sample_audit_requirements_structure)

        def sample_audit_uncovered_and_orphans():
            expect(sample_audit_data is not None, "audit output unavailable")
            expect(
                sample_audit_data.get("uncovered_criteria") == ["R1/b"],
                "uncovered_criteria must be exactly [R1/b]",
            )
            expect(
                sample_audit_data.get("orphan_task_ids") == ["T3"],
                "orphan_task_ids must be exactly [T3]",
            )

        record("sample_audit_uncovered_and_orphans",
               sample_audit_uncovered_and_orphans)

        def sample_audit_summary():
            expect(sample_audit_data is not None, "audit output unavailable")
            summary = sample_audit_data.get("summary")
            expect(isinstance(summary, dict), "summary must be an object")
            expect(summary.get("criterion_count") == 3, "criterion_count must be 3")
            expect(summary.get("covered_count") == 2, "covered_count must be 2")
            expect(summary.get("uncovered_count") == 1, "uncovered_count must be 1")
            expect(summary.get("orphan_count") == 1, "orphan_count must be 1")

        record("sample_audit_summary", sample_audit_summary)

        def sample_audit_graph():
            expect(sample_audit_data is not None, "audit output unavailable")
            assert_task_graph(sample_audit_data, ["T1", "T2", "T3"], [])

        record("sample_audit_task_graph", sample_audit_graph)

        def sample_audit_gate():
            expect(sample_audit_data is not None, "audit output unavailable")
            gate = sample_audit_data.get("gate")
            expect(gate_state(gate) == "blocked", "gate must be blocked")
            reasons = gate_reasons(gate)
            expect(
                any(isinstance(r, str) and "R1/b" in r for r in reasons),
                "blocked gate reasons must contain R1/b",
            )
            expect(
                all(isinstance(r, str) for r in reasons),
                "gate reasons must be strings for deterministic ordering",
            )
            expect(
                reasons == sorted(reasons),
                "gate reasons must be sorted lexicographically",
            )

        record("sample_audit_gate_blocked", sample_audit_gate)

        sample_audit_run2 = execute(
            "audit", sample_req, sample_tasks, "sample_audit_second"
        )

        def sample_audit_repeat_bytes():
            assert_success(sample_audit_run)
            assert_success(sample_audit_run2)
            expect(
                sample_audit_run["output_bytes"] == sample_audit_run2["output_bytes"],
                "repeated audit runs must produce byte-identical output",
            )

        record("sample_audit_repeat_byte_identical", sample_audit_repeat_bytes)

        sample_repair_run = execute(
            "repair", sample_req, sample_tasks, "sample_repair_first"
        )
        sample_repair_data_holder = [None]

        def sample_repair_cli_and_json():
            assert_success(sample_repair_run)
            sample_repair_data_holder[0] = parse_output(sample_repair_run)

        record("sample_repair_cli_and_json", sample_repair_cli_and_json)
        sample_repair_data = sample_repair_data_holder[0]

        def sample_repair_semantics():
            expect(sample_repair_data is not None, "repair output unavailable")
            validate_repair_output(sample_repair_data, sample_req, sample_tasks)

        record("sample_repair_generated_tasks_and_summary",
               sample_repair_semantics)

        sample_repair_run2 = execute(
            "repair", sample_req, sample_tasks, "sample_repair_second"
        )

        def sample_repair_repeat_bytes():
            assert_success(sample_repair_run)
            assert_success(sample_repair_run2)
            expect(
                sample_repair_run["output_bytes"] == sample_repair_run2["output_bytes"],
                "repeated repair runs must produce byte-identical output",
            )

        record("sample_repair_repeat_byte_identical", sample_repair_repeat_bytes)

        mutated_tasks = copy.deepcopy(sample_tasks)
        mutated_tasks["tasks"][1]["covers"].append(
            {"requirement": "R1", "criteria": ["b"]}
        )

        mutated_audit_run = execute(
            "audit", sample_req, mutated_tasks, "mutated_t2_audit"
        )
        mutated_audit_holder = [None]

        def mutated_audit_cli():
            assert_success(mutated_audit_run)
            mutated_audit_holder[0] = parse_output(mutated_audit_run)

        record("mutated_t2_audit_cli", mutated_audit_cli)
        mutated_audit_data = mutated_audit_holder[0]

        def mutated_audit_gate_ready():
            expect(mutated_audit_data is not None, "mutated audit unavailable")
            expect(
                mutated_audit_data.get("uncovered_criteria") == [],
                "mutated uncovered_criteria must be empty",
            )
            summary = mutated_audit_data.get("summary")
            expect(
                isinstance(summary, dict) and summary.get("uncovered_count") == 0,
                "mutated uncovered_count must be 0",
            )
            expect(
                summary.get("covered_count") == 3
                and summary.get("criterion_count") == 3,
                "mutated coverage counts must be 3/3",
            )
            gate = mutated_audit_data.get("gate")
            expect(gate_state(gate) == "ready", "mutated gate must be ready")
            expect(
                gate_reasons(gate) == [],
                "ready gate must have an empty reasons array",
            )

        record("mutated_t2_gate_ready_and_uncovered_zero",
               mutated_audit_gate_ready)

        mutated_repair_run = execute(
            "repair", sample_req, mutated_tasks, "mutated_t2_repair"
        )
        mutated_repair_holder = [None]

        def mutated_repair_cli():
            assert_success(mutated_repair_run)
            mutated_repair_holder[0] = parse_output(mutated_repair_run)

        record("mutated_t2_repair_cli", mutated_repair_cli)

        def mutated_repair_empty():
            data = mutated_repair_holder[0]
            expect(data is not None, "mutated repair output unavailable")
            validate_repair_output(data, sample_req, mutated_tasks)
            expect(data.get("repairs") == [], "no repair should be generated")
            expect(
                data.get("topological_order") == [],
                "topological_order must be empty when no repairs are generated",
            )

        record("mutated_t2_repair_generates_nothing", mutated_repair_empty)

        def add_error_case(name, mode, req_obj, task_obj, expected_code):
            run_result = execute(mode, req_obj, task_obj, name)
            record(name, lambda r=run_result, c=expected_code: assert_error(r, c))

        dup_task_tasks = copy.deepcopy(sample_tasks)
        dup_task_tasks["tasks"][1]["id"] = "T1"
        add_error_case(
            "duplicate_task_id_rejected",
            "audit",
            sample_req,
            dup_task_tasks,
            "DUPLICATE_ID",
        )

        unknown_criterion_tasks = copy.deepcopy(sample_tasks)
        unknown_criterion_tasks["tasks"][0]["covers"][0]["criteria"] = ["missing"]
        add_error_case(
            "unknown_criterion_rejected",
            "audit",
            sample_req,
            unknown_criterion_tasks,
            "UNKNOWN_CRITERION",
        )

        cycle_tasks = copy.deepcopy(sample_tasks)
        cycle_tasks["tasks"][0]["depends_on"] = ["T2"]
        cycle_tasks["tasks"][1]["depends_on"] = ["T1"]
        add_error_case(
            "task_dependency_cycle_rejected",
            "audit",
            sample_req,
            cycle_tasks,
            "TASK_DEPENDENCY_CYCLE",
        )

        dup_req = copy.deepcopy(sample_req)
        dup_req["requirements"][1]["id"] = "R1"
        add_error_case(
            "duplicate_requirement_id_rejected",
            "audit",
            dup_req,
            sample_tasks,
            "DUPLICATE_ID",
        )

        bad_priority_req = copy.deepcopy(sample_req)
        bad_priority_req["requirements"][0]["priority"] = "urgent"
        add_error_case(
            "invalid_priority_rejected",
            "audit",
            bad_priority_req,
            sample_tasks,
            "INVALID_INPUT",
        )

        invalid_status_tasks = copy.deepcopy(sample_tasks)
        invalid_status_tasks["tasks"][0]["status"] = "blocked"
        add_error_case(
            "invalid_task_status_rejected",
            "audit",
            sample_req,
            invalid_status_tasks,
            "INVALID_INPUT",
        )

        unknown_requirement_tasks = copy.deepcopy(sample_tasks)
        unknown_requirement_tasks["tasks"][0]["covers"] = [
            {"requirement": "R9", "criteria": ["a"]}
        ]
        add_error_case(
            "unknown_requirement_rejected",
            "audit",
            sample_req,
            unknown_requirement_tasks,
            "UNKNOWN_REQUIREMENT",
        )

        unknown_task_tasks = copy.deepcopy(sample_tasks)
        unknown_task_tasks["tasks"][0]["depends_on"] = ["T9"]
        add_error_case(
            "unknown_task_dependency_rejected",
            "audit",
            sample_req,
            unknown_task_tasks,
            "UNKNOWN_TASK",
        )

        dup_criterion_req = copy.deepcopy(sample_req)
        dup_criterion_req["requirements"][0]["criteria"].append(
            {"id": "a", "text": "Duplicate criterion"}
        )
        add_error_case(
            "duplicate_criterion_id_rejected",
            "audit",
            dup_criterion_req,
            sample_tasks,
            "DUPLICATE_ID",
        )

        empty_criteria_req = copy.deepcopy(sample_req)
        empty_criteria_req["requirements"][1]["criteria"] = []
        add_error_case(
            "empty_requirement_criteria_rejected",
            "audit",
            empty_criteria_req,
            sample_tasks,
            "INVALID_INPUT",
        )

        add_error_case(
            "repair_duplicate_task_id_rejected",
            "repair",
            sample_req,
            dup_task_tasks,
            "DUPLICATE_ID",
        )

        add_error_case(
            "repair_unknown_criterion_rejected",
            "repair",
            sample_req,
            unknown_criterion_tasks,
            "UNKNOWN_CRITERION",
        )

        extended_req = {
            "requirements": [
                {
                    "id": "R2",
                    "title": "Should requirement",
                    "priority": "should",
                    "owner": "owner2",
                    "criteria": [
                        {"id": "b", "text": "R2 b"},
                        {"id": "a", "text": "R2 a"},
                    ],
                },
                {
                    "id": "R10",
                    "title": "Could requirement",
                    "priority": "could",
                    "owner": "owner10",
                    "criteria": [{"id": "a", "text": "R10 a"}],
                },
                {
                    "id": "R1",
                    "title": "Must requirement",
                    "priority": "must",
                    "owner": "owner1",
                    "criteria": [
                        {"id": "b", "text": "R1 b"},
                        {"id": "a", "text": "R1 a"},
                    ],
                },
            ]
        }

        extended_tasks = {
            "tasks": [
                {
                    "id": "T2",
                    "title": "Task 2",
                    "owner": "dev",
                    "status": "doing",
                    "depends_on": ["T1"],
                    "covers": [{"requirement": "R2", "criteria": ["a"]}],
                },
                {
                    "id": "T3",
                    "title": "Task 3",
                    "owner": "dev",
                    "status": "todo",
                    "depends_on": ["T1"],
                    "covers": [{"requirement": "R1", "criteria": []}],
                },
                {
                    "id": "T1",
                    "title": "Task 1",
                    "owner": "dev",
                    "status": "done",
                    "depends_on": [],
                    "covers": [{"requirement": "R1", "criteria": ["a"]}],
                },
            ]
        }

        extended_run = execute(
            "audit", extended_req, extended_tasks, "extended_sort_gate_graph"
        )
        extended_holder = [None]

        def extended_cli():
            assert_success(extended_run)
            extended_holder[0] = parse_output(extended_run)

        record("extended_audit_cli", extended_cli)
        extended_data = extended_holder[0]

        def extended_sort_and_counts():
            expect(extended_data is not None, "extended audit unavailable")
            reqs = extended_data.get("requirements")
            expect(isinstance(reqs, list), "requirements must be a list")
            expect(
                [r.get("id") for r in reqs] == ["R1", "R10", "R2"],
                "requirements must be sorted lexicographically by id",
            )
            r2 = req_entry(extended_data, "R2")
            expect(
                [c.get("id") for c in r2.get("criteria", [])] == ["a", "b"],
                "criteria must be sorted by criterion id",
            )
            expect(
                crit_entry(r2, "a").get("covered_by_done") is False,
                "doing task must not set covered_by_done",
            )
            expect(
                crit_entry(req_entry(extended_data, "R1"), "a").get("covered_by_done")
                is True,
                "done task must set covered_by_done",
            )

            uncovered = extended_data.get("uncovered_criteria")
            expect(
                uncovered == ["R1/b", "R10/a", "R2/b"],
                "uncovered_criteria sorting/count mismatch: %r" % (uncovered,),
            )
            summary = extended_data.get("summary")
            expect(
                isinstance(summary, dict)
                and summary.get("criterion_count") == 5
                and summary.get("covered_count") == 2
                and summary.get("uncovered_count") == 3
                and summary.get("orphan_count") == 1,
                "extended summary mismatch: %r" % (summary,),
            )
            expect(
                extended_data.get("orphan_task_ids") == ["T3"],
                "T3 with only empty criteria arrays must be the sole orphan",
            )

        record("extended_requirement_criterion_and_summary_sorting",
               extended_sort_and_counts)

        def extended_gate_and_graph():
            expect(extended_data is not None, "extended audit unavailable")
            gate = extended_data.get("gate")
            expect(gate_state(gate) == "blocked", "gate must be blocked")
            reasons = gate_reasons(gate)
            expect(
                all(isinstance(r, str) for r in reasons),
                "gate reasons must be strings",
            )
            expect(
                any("R1/b" in r for r in reasons),
                "must-uncovered R1/b must block",
            )
            expect(
                any("R2/b" in r for r in reasons),
                "should-uncovered R2/b must block",
            )
            expect(
                not any("R10/a" in r for r in reasons),
                "could-uncovered R10/a must not be a gate blocker",
            )
            expect(
                reasons == sorted(reasons),
                "gate reasons must have stable lexicographic order",
            )
            assert_task_graph(
                extended_data,
                ["T1", "T2", "T3"],
                [("T1", "T2"), ("T1", "T3")],
            )

        record("extended_gate_reasons_and_task_graph",
               extended_gate_and_graph)

        could_only_req = {
            "requirements": [
                {
                    "id": "R1",
                    "title": "Must",
                    "priority": "must",
                    "owner": "o1",
                    "criteria": [{"id": "a", "text": "must criterion"}],
                },
                {
                    "id": "R2",
                    "title": "Should",
                    "priority": "should",
                    "owner": "o2",
                    "criteria": [{"id": "a", "text": "should criterion"}],
                },
                {
                    "id": "R3",
                    "title": "Could",
                    "priority": "could",
                    "owner": "o3",
                    "criteria": [{"id": "a", "text": "could criterion"}],
                },
            ]
        }
        could_only_tasks = {
            "tasks": [
                {
                    "id": "T1",
                    "title": "Done must",
                    "owner": "dev",
                    "status": "done",
                    "depends_on": [],
                    "covers": [{"requirement": "R1", "criteria": ["a"]}],
                },
                {
                    "id": "T2",
                    "title": "Todo should",
                    "owner": "dev",
                    "status": "todo",
                    "depends_on": [],
                    "covers": [{"requirement": "R2", "criteria": ["a"]}],
                },
            ]
        }

        could_audit_run = execute(
            "audit", could_only_req, could_only_tasks, "could_only_audit"
        )
        could_audit_holder = [None]

        def could_audit_cli():
            assert_success(could_audit_run)
            could_audit_holder[0] = parse_output(could_audit_run)

        record("could_only_audit_cli", could_audit_cli)

        def could_only_gate_ready():
            data = could_audit_holder[0]
            expect(data is not None, "could-only audit unavailable")
            expect(
                data.get("uncovered_criteria") == ["R3/a"],
                "only the could criterion should be uncovered",
            )
            expect(gate_state(data.get("gate")) == "ready",
                   "uncovered could criterion must not block gate")
            expect(gate_reasons(data.get("gate")) == [],
                   "ready gate reasons must be empty")
            req3 = req_entry(data, "R3")
            expect(req3.get("status") == "uncovered", "R3 status must be uncovered")

        record("could_only_uncovered_does_not_block_gate",
               could_only_gate_ready)

        could_repair_run = execute(
            "repair", could_only_req, could_only_tasks, "could_only_repair"
        )
        could_repair_holder = [None]

        def could_repair_cli():
            assert_success(could_repair_run)
            could_repair_holder[0] = parse_output(could_repair_run)

        record("could_only_repair_cli", could_repair_cli)

        def could_repair_semantics():
            data = could_repair_holder[0]
            expect(data is not None, "could-only repair unavailable")
            validate_repair_output(data, could_only_req, could_only_tasks)
            expect(
                [t.get("id") for t in data.get("repairs", [])]
                == ["repair:R3:a", "review:R3"],
                "uncovered could criterion must still get repair and review",
            )

        record("could_criterion_still_repaired", could_repair_semantics)

        empty_tasks_req = {
            "requirements": [
                {
                    "id": "R2",
                    "title": "Should",
                    "priority": "should",
                    "owner": "o2",
                    "criteria": [{"id": "c", "text": "R2 c"}],
                },
                {
                    "id": "R1",
                    "title": "Must",
                    "priority": "must",
                    "owner": "o1",
                    "criteria": [
                        {"id": "b", "text": "R1 b"},
                        {"id": "a", "text": "R1 a"},
                    ],
                },
            ]
        }
        empty_tasks = {"tasks": []}

        empty_tasks_run = execute(
            "audit", empty_tasks_req, empty_tasks, "empty_tasks_audit"
        )
        empty_tasks_holder = [None]

        def empty_tasks_cli():
            assert_success(empty_tasks_run)
            empty_tasks_holder[0] = parse_output(empty_tasks_run)

        record("empty_tasks_array_is_valid", empty_tasks_cli)

        def empty_tasks_semantics():
            data = empty_tasks_holder[0]
            expect(data is not None, "empty-task audit unavailable")
            expect(
                data.get("uncovered_criteria") == ["R1/a", "R1/b", "R2/c"],
                "empty tasks uncovered list mismatch",
            )
            expect(data.get("orphan_task_ids") == [], "no orphan tasks expected")
            assert_task_graph(data, [], [])
            summary = data.get("summary")
            expect(
                summary.get("criterion_count") == 3
                and summary.get("covered_count") == 0
                and summary.get("uncovered_count") == 3
                and summary.get("orphan_count") == 0,
                "empty tasks summary mismatch",
            )
            gate = data.get("gate")
            expect(gate_state(gate) == "blocked", "empty tasks gate must be blocked")
            reasons = gate_reasons(gate)
            expected_refs = ["R1/a", "R1/b", "R2/c"]
            expect(
                all(
                    any(ref in reason for reason in reasons if isinstance(reason, str))
                    for ref in expected_refs
                ),
                "empty-task gate reasons must contain all uncovered must/should criteria",
            )
            expect(reasons == sorted(reasons), "gate reasons must be sorted")

        record("empty_tasks_audit_semantics", empty_tasks_semantics)

        orphan_req = {
            "requirements": [
                {
                    "id": "R1",
                    "title": "Req",
                    "priority": "must",
                    "owner": "owner",
                    "criteria": [{"id": "a", "text": "Criterion A"}],
                }
            ]
        }
        orphan_tasks = {
            "tasks": [
                {
                    "id": "Z2",
                    "title": "empty covers",
                    "owner": "dev",
                    "status": "todo",
                    "depends_on": [],
                    "covers": [],
                },
                {
                    "id": "Z5",
                    "title": "done cover",
                    "owner": "dev",
                    "status": "done",
                    "depends_on": [],
                    "covers": [{"requirement": "R1", "criteria": ["a"]}],
                },
                {
                    "id": "Z3",
                    "title": "todo cover",
                    "owner": "dev",
                    "status": "todo",
                    "depends_on": [],
                    "covers": [{"requirement": "R1", "criteria": ["a"]}],
                },
                {
                    "id": "Z1",
                    "title": "empty criteria array",
                    "owner": "dev",
                    "status": "todo",
                    "depends_on": [],
                    "covers": [{"requirement": "R1", "criteria": []}],
                },
            ]
        }

        orphan_run = execute("audit", orphan_req, orphan_tasks, "orphan_semantics")
        orphan_holder = [None]

        def orphan_cli():
            assert_success(orphan_run)
            orphan_holder[0] = parse_output(orphan_run)

        record("orphan_audit_cli", orphan_cli)

        def orphan_semantics():
            data = orphan_holder[0]
            expect(data is not None, "orphan audit unavailable")
            expect(
                data.get("orphan_task_ids") == ["Z1", "Z2"],
                "orphans must include empty covers and all-empty criteria, sorted by id",
            )
            r1 = req_entry(data, "R1")
            crit = crit_entry(r1, "a")
            expect(crit.get("covered") is True, "R1/a must be covered")
            expect(
                set(crit.get("covering_tasks", [])) == {"Z3", "Z5"},
                "covering_tasks must include both covering tasks",
            )
            expect(
                crit.get("covered_by_done") is True,
                "at least one done covering task must make covered_by_done true",
            )
            expect(r1.get("status") == "covered", "R1 must be fully covered")
            summary = data.get("summary")
            expect(
                summary.get("orphan_count") == 2,
                "orphan_count must be 2",
            )

        record("orphan_rules_and_done_coverage", orphan_semantics)

        multi_repair_req = {
            "requirements": [
                {
                    "id": "R1",
                    "title": "Req 1",
                    "priority": "must",
                    "owner": "alice",
                    "criteria": [
                        {"id": "a", "text": "R1 alpha"},
                        {"id": "b", "text": "R1 beta"},
                        {"id": "c", "text": "R1 gamma"},
                    ],
                },
                {
                    "id": "R2",
                    "title": "Req 2",
                    "priority": "should",
                    "owner": "bob",
                    "criteria": [{"id": "a", "text": "R2 alpha"}],
                },
                {
                    "id": "R3",
                    "title": "Req 3",
                    "priority": "could",
                    "owner": "carol",
                    "criteria": [{"id": "a", "text": "R3 alpha"}],
                },
            ]
        }
        multi_repair_tasks = {
            "tasks": [
                {
                    "id": "T1",
                    "title": "Cover one",
                    "owner": "dev",
                    "status": "done",
                    "depends_on": [],
                    "covers": [{"requirement": "R1", "criteria": ["a"]}],
                }
            ]
        }

        multi_run = execute(
            "repair", multi_repair_req, multi_repair_tasks, "multi_requirement_repair"
        )
        multi_holder = [None]

        def multi_repair_cli():
            assert_success(multi_run)
            multi_holder[0] = parse_output(multi_run)

        record("multi_requirement_repair_cli", multi_repair_cli)

        def multi_repair_semantics():
            data = multi_holder[0]
            expect(data is not None, "multi repair output unavailable")
            validate_repair_output(data, multi_repair_req, multi_repair_tasks)

            repairs = data.get("repairs", [])
            by_id = {t["id"]: t for t in repairs}
            expect(
                set(by_id["review:R1"]["depends_on"])
                == {"repair:R1:b", "repair:R1:c"},
                "review:R1 must depend on both R1 repairs",
            )
            expect(
                by_id["review:R2"]["depends_on"] == ["repair:R2:a"],
                "review:R2 dependency mismatch",
            )
            expect(
                by_id["review:R3"]["depends_on"] == ["repair:R3:a"],
                "review:R3 dependency mismatch",
            )
            expected_order = [
                "repair:R1:b",
                "repair:R1:c",
                "repair:R2:a",
                "repair:R3:a",
                "review:R1",
                "review:R2",
                "review:R3",
            ]
            expect(
                data.get("topological_order") == expected_order,
                "topological order must be deterministic lexicographic ready order",
            )

        record("multi_requirement_repair_ordering_and_dependencies",
               multi_repair_semantics)

    except Exception as exc:
        checks.append({"name": "unhandled_test_error", "pass": False})
        failures.append("unhandled_test_error: %s: %s" % (type(exc).__name__, exc))
    finally:
        if tmp_root is not None:
            shutil.rmtree(tmp_root, ignore_errors=True)

    return {
        "pass": len(failures) == 0,
        "checks": checks,
        "failures": failures,
    }


if __name__ == "__main__":
    try:
        result = run_check_script()
    except Exception as exc:
        result = {
            "pass": False,
            "checks": [{"name": "fatal_script_error", "pass": False}],
            "failures": ["fatal_script_error: %s: %s" % (type(exc).__name__, exc)],
        }

    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if result.get("pass") else 1)
