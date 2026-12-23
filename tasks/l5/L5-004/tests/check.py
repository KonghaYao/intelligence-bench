import copy
import heapq
import json
import os
import subprocess
import sys
import tempfile


class Evaluator:
    def __init__(self):
        self.checks = []
        self.failures = []

    def add(self, name, condition, detail=""):
        ok = bool(condition)
        self.checks.append({"name": name, "pass": ok})
        if not ok:
            msg = name if not detail else f"{name}: {detail}"
            self.failures.append(msg)
        return ok


def run_module(workspace, args, timeout=30):
    env = os.environ.copy()
    env["PYTHONPATH"] = workspace
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "backfill_planner"] + list(args),
            cwd=workspace,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return {
            "rc": proc.returncode,
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
            "timeout": False,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "rc": None,
            "stdout": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
            "stderr": "TIMEOUT",
            "timeout": True,
        }


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)


def read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def parse_jsonl(path):
    raw = read_bytes(path)
    text = raw.decode("utf-8")
    events = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception as exc:
            raise ValueError(f"invalid JSONL at line {lineno}: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"JSONL line {lineno} is not an object")
        events.append(obj)
    return raw, events


def extract_task_records(data, expected_ids):
    result = {}

    def visit(obj):
        if isinstance(obj, dict):
            for key in ("id", "task", "task_id", "name"):
                tid = obj.get(key)
                if (
                    isinstance(tid, str)
                    and tid in expected_ids
                    and ("status" in obj or "attempts" in obj)
                ):
                    result.setdefault(tid, obj)

            for key, value in obj.items():
                if (
                    isinstance(key, str)
                    and key in expected_ids
                    and isinstance(value, dict)
                    and ("status" in value or "attempts" in value)
                ):
                    result.setdefault(key, value)
                visit(value)
        elif isinstance(obj, list):
            for item in obj:
                visit(item)

    visit(data)
    return result


def kahn_lexicographic(task_map):
    indegree = {}
    dependents = {tid: [] for tid in task_map}

    for tid, task in task_map.items():
        deps = task.get("depends_on", [])
        if not isinstance(deps, list):
            raise ValueError(f"depends_on is not a list for {tid}")
        unique_deps = set()
        for dep in deps:
            if not isinstance(dep, str) or dep not in task_map:
                raise ValueError(f"missing dependency {dep!r} for {tid}")
            if dep in unique_deps:
                raise ValueError(f"duplicate dependency {dep!r} for {tid}")
            unique_deps.add(dep)
        indegree[tid] = len(unique_deps)
        for dep in unique_deps:
            dependents[dep].append(tid)

    heap = [tid for tid, deg in indegree.items() if deg == 0]
    heapq.heapify(heap)
    order = []
    while heap:
        tid = heapq.heappop(heap)
        order.append(tid)
        for nxt in dependents[tid]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(heap, nxt)

    if len(order) != len(task_map):
        raise ValueError("cycle in plan dependencies")
    return order


def stdout_has_line(text, expected):
    return any(line.strip() == expected for line in text.splitlines())


def main():
    ev = Evaluator()

    if len(sys.argv) != 2:
        ev.add("cli_arguments", False, "usage: python3 check.py <workspace_dir>")
        result = {"pass": False, "checks": ev.checks, "failures": ev.failures}
        print(json.dumps(result, ensure_ascii=False))
        return 1

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        ev.add("workspace_exists", False, f"not a directory: {workspace}")
        result = {"pass": False, "checks": ev.checks, "failures": ev.failures}
        print(json.dumps(result, ensure_ascii=False))
        return 1

    expected_ids = {
        "preflight:users",
        "preflight:orders",
        "part:users:0001",
        "part:users:0002",
        "part:users:0003",
        "part:orders:0001",
        "part:orders:0002",
        "verify:users",
        "verify:orders",
    }

    try:
        with tempfile.TemporaryDirectory(prefix="backfill_check_") as tmp:
            base_spec = {
                "job": "profile_v2",
                "max_parallel": 4,
                "tables": [
                    {
                        "name": "users",
                        "rows": 250000,
                        "partition_size": 100000,
                        "depends_on": [],
                        "keys": ["id"],
                    },
                    {
                        "name": "orders",
                        "rows": 150000,
                        "partition_size": 100000,
                        "depends_on": ["users"],
                        "keys": ["order_id"],
                    },
                ],
            }

            spec_path = os.path.join(tmp, "spec.json")
            plan_path = os.path.join(tmp, "plan.json")
            plan_path_2 = os.path.join(tmp, "plan2.json")
            write_json(spec_path, base_spec)

            # -------------------- plan positive case --------------------
            plan_ok = False
            plan_map = {}
            try:
                p1 = run_module(
                    workspace, ["plan", "--spec", spec_path, "--out", plan_path]
                )
                ev.add(
                    "plan_exit_zero",
                    p1["rc"] == 0,
                    f"rc={p1['rc']}, stderr={p1['stderr'][:500]!r}",
                )
                ev.add(
                    "plan_creates_output",
                    os.path.isfile(plan_path),
                    "plan output file was not created",
                )
                if os.path.isfile(plan_path):
                    plan_raw_1 = read_bytes(plan_path)
                    plan = read_json(plan_path)
                    plan_ok = isinstance(plan, dict)

                    p2 = run_module(
                        workspace, ["plan", "--spec", spec_path, "--out", plan_path_2]
                    )
                    ev.add(
                        "plan_repeat_exit_zero",
                        p2["rc"] == 0,
                        f"rc={p2['rc']}, stderr={p2['stderr'][:500]!r}",
                    )
                    if os.path.isfile(plan_path_2):
                        ev.add(
                            "plan_repeat_byte_identical",
                            plan_raw_1 == read_bytes(plan_path_2),
                            "two identical plan invocations produced different bytes",
                        )
                    else:
                        ev.add(
                            "plan_repeat_byte_identical",
                            False,
                            "second plan output file missing",
                        )

                    if plan_ok:
                        ev.add("plan_job", plan.get("job") == "profile_v2", repr(plan.get("job")))
                        ev.add(
                            "plan_max_parallel",
                            plan.get("max_parallel") == 4,
                            repr(plan.get("max_parallel")),
                        )

                        tasks = plan.get("tasks")
                        ev.add(
                            "plan_tasks_is_list",
                            isinstance(tasks, list),
                            f"type={type(tasks).__name__}",
                        )

                        if isinstance(tasks, list):
                            ids = [t.get("id") for t in tasks if isinstance(t, dict)]
                            ev.add(
                                "plan_task_count_9",
                                len(tasks) == 9 and len(ids) == 9,
                                f"tasks={len(tasks)}, valid_ids={len(ids)}",
                            )
                            ev.add(
                                "plan_exact_task_ids",
                                set(ids) == expected_ids and len(set(ids)) == len(ids),
                                f"ids={ids}",
                            )
                            ev.add(
                                "plan_tasks_sorted_by_id",
                                ids == sorted(ids),
                                f"ids={ids}",
                            )

                            duplicate_found = False
                            seen = set()
                            for tid in ids:
                                if not isinstance(tid, str) or tid in seen:
                                    duplicate_found = True
                                seen.add(tid)
                            ev.add(
                                "plan_no_duplicate_task_ids",
                                not duplicate_found,
                                f"ids={ids}",
                            )

                            plan_map = {
                                t.get("id"): t
                                for t in tasks
                                if isinstance(t, dict) and isinstance(t.get("id"), str)
                            }

                            summary = plan.get("summary")
                            ev.add(
                                "plan_summary",
                                isinstance(summary, dict)
                                and summary.get("task_count") == 9
                                and summary.get("partition_count") == 5
                                and summary.get("table_count") == 2,
                                f"summary={summary!r}",
                            )

                            if expected_ids.issubset(plan_map.keys()):
                                def deps_of(tid):
                                    deps = plan_map[tid].get("depends_on")
                                    return deps if isinstance(deps, list) else None

                                ev.add(
                                    "preflight_users_no_deps",
                                    deps_of("preflight:users") == [],
                                    f"deps={deps_of('preflight:users')!r}",
                                )
                                ev.add(
                                    "preflight_orders_no_deps",
                                    deps_of("preflight:orders") == [],
                                    f"deps={deps_of('preflight:orders')!r}",
                                )

                                users_part_ids = [
                                    "part:users:0001",
                                    "part:users:0002",
                                    "part:users:0003",
                                ]
                                orders_part_ids = [
                                    "part:orders:0001",
                                    "part:orders:0002",
                                ]

                                for pid in users_part_ids:
                                    deps = deps_of(pid)
                                    ev.add(
                                        f"{pid}_dependency",
                                        isinstance(deps, list)
                                        and len(deps) == 1
                                        and deps[0] == "preflight:users",
                                        f"deps={deps!r}",
                                    )

                                for pid in orders_part_ids:
                                    deps = deps_of(pid)
                                    ev.add(
                                        f"{pid}_dependency",
                                        isinstance(deps, list)
                                        and len(deps) == 2
                                        and set(deps)
                                        == {"preflight:orders", "verify:users"},
                                        f"deps={deps!r}",
                                    )

                                vu = deps_of("verify:users")
                                ev.add(
                                    "verify_users_dependencies",
                                    isinstance(vu, list)
                                    and len(vu) == 3
                                    and set(vu) == set(users_part_ids),
                                    f"deps={vu!r}",
                                )

                                vo = deps_of("verify:orders")
                                ev.add(
                                    "verify_orders_dependencies",
                                    isinstance(vo, list)
                                    and len(vo) == 2
                                    and set(vo) == set(orders_part_ids),
                                    f"deps={vo!r}",
                                )

                                ranges = {
                                    "part:users:0001": (0, 100000),
                                    "part:users:0002": (100000, 200000),
                                    "part:users:0003": (200000, 250000),
                                    "part:orders:0001": (0, 100000),
                                    "part:orders:0002": (100000, 150000),
                                }
                                idem_keys = []
                                for pid, (start, end) in ranges.items():
                                    task = plan_map[pid]
                                    table = "users" if "users" in pid else "orders"
                                    ev.add(
                                        f"{pid}_range",
                                        task.get("start") == start
                                        and task.get("end") == end,
                                        f"start={task.get('start')!r}, end={task.get('end')!r}",
                                    )
                                    ev.add(
                                        f"{pid}_table_kind_deps",
                                        task.get("table") == table
                                        and isinstance(task.get("kind"), str)
                                        and bool(task.get("kind", "").strip())
                                        and isinstance(task.get("depends_on"), list),
                                        f"table={task.get('table')!r}, kind={task.get('kind')!r}",
                                    )
                                    ev.add(
                                        f"{pid}_max_attempts_3",
                                        task.get("max_attempts") == 3
                                        and not isinstance(task.get("max_attempts"), bool),
                                        f"max_attempts={task.get('max_attempts')!r}",
                                    )
                                    key = task.get("idempotency_key")
                                    key_ok = (
                                        isinstance(key, str)
                                        and "profile_v2" in key
                                        and table in key
                                        and str(start) in key
                                        and str(end) in key
                                    )
                                    ev.add(
                                        f"{pid}_idempotency_key",
                                        key_ok,
                                        f"idempotency_key={key!r}",
                                    )
                                    if isinstance(key, str):
                                        idem_keys.append(key)
                                    ev.add(
                                        f"{pid}_command_acceptance",
                                        isinstance(task.get("command"), str)
                                        and bool(task.get("command", "").strip())
                                        and isinstance(task.get("acceptance"), str)
                                        and bool(task.get("acceptance", "").strip()),
                                        f"command={task.get('command')!r}, "
                                        f"acceptance={task.get('acceptance')!r}",
                                    )
                                ev.add(
                                    "partition_idempotency_keys_unique",
                                    len(idem_keys) == 5
                                    and len(set(idem_keys)) == 5,
                                    f"keys={idem_keys!r}",
                                )

                                try:
                                    expected_topo = kahn_lexicographic(plan_map)
                                    topo = plan.get("topological_order")
                                    ev.add(
                                        "topological_order_exact_kahn_lex",
                                        isinstance(topo, list)
                                        and topo == expected_topo,
                                        f"actual={topo!r}, expected={expected_topo!r}",
                                    )
                                except Exception as exc:
                                    ev.add(
                                        "topological_order_exact_kahn_lex",
                                        False,
                                        f"cannot validate plan graph: {exc}",
                                    )
                            else:
                                ev.add(
                                    "plan_required_tasks_present",
                                    False,
                                    f"missing={sorted(expected_ids - set(plan_map.keys()))}",
                                )
            except Exception as exc:
                ev.add("plan_positive_exception", False, repr(exc))

            # -------------------- invalid specs --------------------
            try:
                index = 0

                def expect_spec_error(label, spec_obj, expected_prefix):
                    nonlocal index
                    index += 1
                    sp = os.path.join(tmp, f"bad_spec_{index}.json")
                    op = os.path.join(tmp, f"bad_out_{index}.json")
                    write_json(sp, spec_obj)
                    if os.path.exists(op):
                        os.remove(op)
                    res = run_module(
                        workspace, ["plan", "--spec", sp, "--out", op]
                    )
                    ok = (
                        res["rc"] == 2
                        and res["stderr"].startswith(expected_prefix)
                        and not os.path.exists(op)
                    )
                    ev.add(
                        f"spec_error_{label}",
                        ok,
                        f"rc={res['rc']}, stderr={res['stderr'][:300]!r}, "
                        f"output_exists={os.path.exists(op)}",
                    )

                s = copy.deepcopy(base_spec)
                s["job"] = ""
                expect_spec_error("empty_job", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["job"] = 123
                expect_spec_error("non_string_job", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["max_parallel"] = 0
                expect_spec_error("max_parallel_zero", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["max_parallel"] = True
                expect_spec_error("max_parallel_boolean", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["tables"] = []
                expect_spec_error("empty_tables", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["tables"][0]["rows"] = 0
                expect_spec_error("rows_zero", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["tables"][0]["rows"] = -5
                expect_spec_error("rows_negative", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["tables"][0]["partition_size"] = 0
                expect_spec_error("partition_size_zero", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["tables"][0]["keys"] = []
                expect_spec_error("empty_keys", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["tables"][0]["keys"] = [123]
                expect_spec_error("invalid_key_column", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["tables"][0]["depends_on"] = "users"
                expect_spec_error("invalid_depends_on_type", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                del s["tables"][0]["keys"]
                expect_spec_error("missing_keys", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["tables"][1]["name"] = "users"
                expect_spec_error("duplicate_table_name", s, "INVALID_SPEC:")

                s = copy.deepcopy(base_spec)
                s["tables"][0]["depends_on"] = ["ghost_table"]
                expect_spec_error("unknown_table_dependency", s, "UNKNOWN_TABLE:")

                s = {
                    "job": "cycle_job",
                    "max_parallel": 2,
                    "tables": [
                        {
                            "name": "a",
                            "rows": 10,
                            "partition_size": 5,
                            "depends_on": ["b"],
                            "keys": ["id"],
                        },
                        {
                            "name": "b",
                            "rows": 10,
                            "partition_size": 5,
                            "depends_on": ["a"],
                            "keys": ["id"],
                        },
                    ],
                }
                expect_spec_error(
                    "table_dependency_cycle", s, "TABLE_DEPENDENCY_CYCLE:"
                )
            except Exception as exc:
                ev.add("invalid_spec_group_exception", False, repr(exc))

            # -------------------- run positive case --------------------
            if not plan_ok or not os.path.isfile(plan_path):
                ev.add(
                    "run_tests_prerequisite",
                    False,
                    "valid plan output unavailable; cannot execute run tests",
                )
            else:
                try:
                    state_path = os.path.join(tmp, "state_ok.json")
                    log_path = os.path.join(tmp, "events_ok.jsonl")

                    fresh = run_module(
                        workspace,
                        [
                            "run",
                            "--plan",
                            plan_path,
                            "--state",
                            state_path,
                            "--log",
                            log_path,
                        ],
                    )
                    ev.add(
                        "run_first_exit_zero",
                        fresh["rc"] == 0,
                        f"rc={fresh['rc']}, stderr={fresh['stderr'][:500]!r}",
                    )
                    ev.add(
                        "run_first_prints_done",
                        stdout_has_line(fresh["stdout"], "DONE"),
                        f"stdout={fresh['stdout'][:300]!r}",
                    )
                    ev.add(
                        "run_first_creates_state_and_log",
                        os.path.isfile(state_path) and os.path.isfile(log_path),
                        "state or log missing",
                    )

                    state_data = read_json(state_path)
                    records = extract_task_records(state_data, expected_ids)
                    ev.add(
                        "run_first_state_has_all_tasks",
                        set(records.keys()) == expected_ids,
                        f"records={sorted(records.keys())}",
                    )
                    ev.add(
                        "run_first_all_completed",
                        all(r.get("status") == "completed" for r in records.values())
                        and set(records.keys()) == expected_ids,
                        f"statuses={{k: v.get('status') for k, v in records.items()}}",
                    )
                    ev.add(
                        "run_first_all_attempts_present",
                        all(
                            isinstance(r.get("attempts"), int)
                            and not isinstance(r.get("attempts"), bool)
                            and r.get("attempts") >= 1
                            for r in records.values()
                        )
                        and set(records.keys()) == expected_ids,
                        f"attempts={{k: v.get('attempts') for k, v in records.items()}}",
                    )

                    _, events = parse_jsonl(log_path)
                    ev.add(
                        "run_first_log_event_fields",
                        len(events) > 0
                        and all(
                            isinstance(e.get("task"), str)
                            and isinstance(e.get("event"), str)
                            and isinstance(e.get("attempt"), int)
                            and not isinstance(e.get("attempt"), bool)
                            and e.get("attempt") >= 0
                            for e in events
                        ),
                        f"events={events[:5]!r}",
                    )
                    success_counts = {}
                    for e in events:
                        if e.get("event") == "success":
                            tid = e.get("task")
                            success_counts[tid] = success_counts.get(tid, 0) + 1
                    ev.add(
                        "run_first_each_task_one_success",
                        set(success_counts.keys()) == expected_ids
                        and all(success_counts.get(tid) == 1 for tid in expected_ids),
                        f"success_counts={success_counts!r}",
                    )

                    # Re-run fully completed state: no execution, deterministic bytes.
                    state_before = read_bytes(state_path)
                    log_before = read_bytes(log_path)
                    again = run_module(
                        workspace,
                        [
                            "run",
                            "--plan",
                            plan_path,
                            "--state",
                            state_path,
                            "--log",
                            log_path,
                        ],
                    )
                    ev.add(
                        "run_completed_rerun_exit_zero",
                        again["rc"] == 0 and stdout_has_line(again["stdout"], "DONE"),
                        f"rc={again['rc']}, stdout={again['stdout'][:200]!r}, "
                        f"stderr={again['stderr'][:300]!r}",
                    )
                    state_after = read_bytes(state_path)
                    log_after = read_bytes(log_path)
                    ev.add(
                        "run_completed_rerun_state_bytes_identical",
                        state_after == state_before,
                        "state changed while all tasks were completed",
                    )
                    ev.add(
                        "run_completed_rerun_log_unchanged",
                        log_after == log_before,
                        "log changed while all tasks were completed",
                    )
                    _, events_after_idle = parse_jsonl(log_path)
                    ev.add(
                        "run_completed_rerun_no_start",
                        not any(
                            e.get("event") == "start" for e in events_after_idle[len(events):]
                        ),
                        "start event emitted for already-completed tasks",
                    )

                    # Selective recovery: set one completed shard back to pending.
                    target_pending = "part:users:0002"
                    mutable_state = read_json(state_path)
                    mutable_records = extract_task_records(
                        mutable_state, expected_ids
                    )
                    if target_pending in mutable_records:
                        mutable_records[target_pending]["status"] = "pending"
                        write_json(state_path, mutable_state)

                        before_selective_log, before_selective_events = parse_jsonl(
                            log_path
                        )
                        selective = run_module(
                            workspace,
                            [
                                "run",
                                "--plan",
                                plan_path,
                                "--state",
                                state_path,
                                "--log",
                                log_path,
                            ],
                        )
                        ev.add(
                            "selective_recovery_exit_zero",
                            selective["rc"] == 0
                            and stdout_has_line(selective["stdout"], "DONE"),
                            f"rc={selective['rc']}, stderr={selective['stderr'][:300]!r}",
                        )
                        after_selective_raw, after_selective_events = parse_jsonl(
                            log_path
                        )
                        ev.add(
                            "selective_recovery_log_append_only",
                            after_selective_raw.startswith(before_selective_log),
                            "existing log prefix changed",
                        )
                        added = after_selective_events[len(before_selective_events):]
                        added_starts = [
                            e.get("task")
                            for e in added
                            if e.get("event") == "start"
                        ]
                        ev.add(
                            "selective_recovery_only_target_starts",
                            added_starts == [target_pending],
                            f"added_starts={added_starts!r}",
                        )
                        added_success = {
                            e.get("task")
                            for e in added
                            if e.get("event") == "success"
                        }
                        ev.add(
                            "selective_recovery_target_succeeds",
                            target_pending in added_success,
                            f"added_success={sorted(added_success)!r}",
                        )
                        selective_state = read_json(state_path)
                        selective_records = extract_task_records(
                            selective_state, expected_ids
                        )
                        ev.add(
                            "selective_recovery_all_completed",
                            set(selective_records.keys()) == expected_ids
                            and all(
                                r.get("status") == "completed"
                                for r in selective_records.values()
                            ),
                            f"statuses={{k: v.get('status') for k, v in selective_records.items()}}",
                        )
                    else:
                        ev.add(
                            "selective_recovery_target_present",
                            False,
                            f"cannot locate {target_pending} in state",
                        )
                except Exception as exc:
                    ev.add("run_positive_recovery_exception", False, repr(exc))

                # -------------------- failure and recovery --------------------
                try:
                    fail_state = os.path.join(tmp, "state_fail.json")
                    fail_log = os.path.join(tmp, "events_fail.jsonl")
                    failed_task = "part:orders:0002"
                    blocked_task = "verify:orders"

                    fail_res = run_module(
                        workspace,
                        [
                            "run",
                            "--plan",
                            plan_path,
                            "--state",
                            fail_state,
                            "--log",
                            fail_log,
                            "--fail",
                            failed_task,
                        ],
                    )
                    ev.add(
                        "failed_run_exit_3",
                        fail_res["rc"] == 3,
                        f"rc={fail_res['rc']}, stderr={fail_res['stderr'][:500]!r}",
                    )
                    ev.add(
                        "failed_run_prints_blocked",
                        stdout_has_line(fail_res["stdout"], "BLOCKED"),
                        f"stdout={fail_res['stdout'][:300]!r}",
                    )

                    fail_state_data = read_json(fail_state)
                    fail_records = extract_task_records(
                        fail_state_data, expected_ids
                    )
                    ev.add(
                        "failed_run_state_has_all_tasks",
                        set(fail_records.keys()) == expected_ids,
                        f"records={sorted(fail_records.keys())}",
                    )
                    ev.add(
                        "failed_run_all_attempts_present",
                        all(
                            isinstance(r.get("attempts"), int)
                            and not isinstance(r.get("attempts"), bool)
                            and r.get("attempts") >= 0
                            for r in fail_records.values()
                        )
                        and set(fail_records.keys()) == expected_ids,
                        f"attempts={{k: v.get('attempts') for k, v in fail_records.items()}}",
                    )

                    rec_failed = fail_records.get(failed_task, {})
                    rec_blocked = fail_records.get(blocked_task, {})
                    ev.add(
                        "failed_task_status_failed",
                        rec_failed.get("status") == "failed",
                        f"status={rec_failed.get('status')!r}",
                    )
                    ev.add(
                        "failed_task_attempts_3",
                        rec_failed.get("attempts") == 3
                        and not isinstance(rec_failed.get("attempts"), bool),
                        f"attempts={rec_failed.get('attempts')!r}",
                    )
                    ev.add(
                        "failed_task_records_error",
                        bool(rec_failed.get("error")),
                        f"error={rec_failed.get('error')!r}",
                    )
                    ev.add(
                        "verify_orders_blocked",
                        rec_blocked.get("status") == "blocked",
                        f"status={rec_blocked.get('status')!r}",
                    )

                    users_ids = {
                        "preflight:users",
                        "part:users:0001",
                        "part:users:0002",
                        "part:users:0003",
                        "verify:users",
                    }
                    other_required_completed = users_ids | {
                        "preflight:orders",
                        "part:orders:0001",
                    }
                    ev.add(
                        "failure_preserves_other_completed_tasks",
                        all(
                            fail_records.get(tid, {}).get("status") == "completed"
                            for tid in other_required_completed
                        ),
                        f"statuses={ {tid: fail_records.get(tid, dict()).get('status') for tid in other_required_completed} }",
                    )

                    _, fail_events = parse_jsonl(fail_log)
                    ev.add(
                        "failure_log_event_fields",
                        len(fail_events) > 0
                        and all(
                            isinstance(e.get("task"), str)
                            and isinstance(e.get("event"), str)
                            and isinstance(e.get("attempt"), int)
                            and not isinstance(e.get("attempt"), bool)
                            and e.get("attempt") >= 0
                            for e in fail_events
                        ),
                        f"events={fail_events[:5]!r}",
                    )
                    ev.add(
                        "failure_log_has_failed_event",
                        any(
                            e.get("task") == failed_task
                            and e.get("event") == "failed"
                            and e.get("attempt") == 3
                            for e in fail_events
                        ),
                        "missing failed event at attempt 3",
                    )
                    ev.add(
                        "failure_log_has_blocked_event",
                        any(
                            e.get("task") == blocked_task
                            and e.get("event") == "blocked"
                            for e in fail_events
                        ),
                        "missing blocked event for verify:orders",
                    )

                    pre_recovery_log_raw, pre_recovery_events = parse_jsonl(
                        fail_log
                    )
                    recovery = run_module(
                        workspace,
                        [
                            "run",
                            "--plan",
                            plan_path,
                            "--state",
                            fail_state,
                            "--log",
                            fail_log,
                        ],
                    )
                    ev.add(
                        "recovery_exit_zero",
                        recovery["rc"] == 0
                        and stdout_has_line(recovery["stdout"], "DONE"),
                        f"rc={recovery['rc']}, stdout={recovery['stdout'][:200]!r}, "
                        f"stderr={recovery['stderr'][:300]!r}",
                    )
                    recovered_state = read_json(fail_state)
                    recovered_records = extract_task_records(
                        recovered_state, expected_ids
                    )
                    ev.add(
                        "recovery_all_completed",
                        set(recovered_records.keys()) == expected_ids
                        and all(
                            r.get("status") == "completed"
                            for r in recovered_records.values()
                        ),
                        f"statuses={{k: v.get('status') for k, v in recovered_records.items()}}",
                    )

                    recovery_raw, recovery_events = parse_jsonl(fail_log)
                    ev.add(
                        "recovery_log_append_only",
                        recovery_raw.startswith(pre_recovery_log_raw),
                        "existing log prefix changed",
                    )
                    rec_added = recovery_events[len(pre_recovery_events):]
                    rec_added_starts = {
                        e.get("task")
                        for e in rec_added
                        if e.get("event") == "start"
                    }
                    ev.add(
                        "recovery_retries_failed_and_blocked",
                        rec_added_starts == {failed_task, blocked_task},
                        f"added_starts={sorted(x for x in rec_added_starts if x is not None)!r}",
                    )
                    ev.add(
                        "recovery_no_start_for_prior_completed",
                        not (
                            rec_added_starts
                            & (other_required_completed - {failed_task, blocked_task})
                        ),
                        f"unexpected starts={sorted(x for x in (rec_added_starts & other_required_completed) if x is not None)!r}",
                    )
                    rec_added_success = {
                        e.get("task")
                        for e in rec_added
                        if e.get("event") == "success"
                    }
                    ev.add(
                        "recovery_failed_and_blocked_success",
                        {failed_task, blocked_task}.issubset(rec_added_success),
                        f"added_success={sorted(x for x in rec_added_success if x is not None)!r}",
                    )
                except Exception as exc:
                    ev.add("run_failure_recovery_exception", False, repr(exc))

            # -------------------- invalid plans --------------------
            try:
                base_plan_for_mutation = read_json(plan_path)
                bad_plan_index = 0

                def expect_invalid_plan(label, content_writer):
                    nonlocal bad_plan_index
                    bad_plan_index += 1
                    bp = os.path.join(tmp, f"bad_plan_{bad_plan_index}.json")
                    st = os.path.join(tmp, f"bad_plan_state_{bad_plan_index}.json")
                    lg = os.path.join(tmp, f"bad_plan_log_{bad_plan_index}.jsonl")
                    content_writer(bp)
                    res = run_module(
                        workspace,
                        [
                            "run",
                            "--plan",
                            bp,
                            "--state",
                            st,
                            "--log",
                            lg,
                        ],
                    )
                    ok = res["rc"] == 2 and res["stderr"].startswith(
                        "INVALID_PLAN:"
                    )
                    ev.add(
                        f"invalid_plan_{label}",
                        ok,
                        f"rc={res['rc']}, stderr={res['stderr'][:300]!r}",
                    )

                def write_malformed(path):
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write("{ this is not valid json")

                expect_invalid_plan("malformed_json", write_malformed)

                def write_missing_dep(path):
                    p = copy.deepcopy(base_plan_for_mutation)
                    for t in p.get("tasks", []):
                        if t.get("id") == "preflight:orders":
                            t["depends_on"] = ["missing:task"]
                            break
                    write_json(path, p)

                expect_invalid_plan("missing_dependency", write_missing_dep)

                def write_duplicate_dep(path):
                    p = copy.deepcopy(base_plan_for_mutation)
                    for t in p.get("tasks", []):
                        if t.get("id") == "verify:users":
                            deps = t.setdefault("depends_on", [])
                            if deps:
                                deps.append(deps[0])
                            else:
                                deps.extend(["part:users:0001", "part:users:0001"])
                            break
                    write_json(path, p)

                expect_invalid_plan("duplicate_dependency", write_duplicate_dep)

                def write_cycle(path):
                    p = copy.deepcopy(base_plan_for_mutation)
                    for t in p.get("tasks", []):
                        if t.get("id") == "verify:users":
                            deps = t.setdefault("depends_on", [])
                            if "verify:orders" not in deps:
                                deps.append("verify:orders")
                            break
                    write_json(path, p)

                expect_invalid_plan("dependency_cycle", write_cycle)

                def write_duplicate_task_id(path):
                    p = copy.deepcopy(base_plan_for_mutation)
                    tasks = p.get("tasks", [])
                    if tasks:
                        tasks.append(copy.deepcopy(tasks[0]))
                    write_json(path, p)

                expect_invalid_plan("duplicate_task_id", write_duplicate_task_id)
            except Exception as exc:
                ev.add("invalid_plan_group_exception", False, repr(exc))

    except Exception as exc:
        ev.add("fatal_test_exception", False, repr(exc))

    all_pass = bool(ev.checks) and all(c["pass"] for c in ev.checks) and not ev.failures
    result = {
        "pass": all_pass,
        "checks": ev.checks,
        "failures": ev.failures,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if all_pass else 1


if __name__ == "__main__":
    sys.exit(main())
