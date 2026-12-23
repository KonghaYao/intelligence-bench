#!/usr/bin/env python3
import copy
import heapq
import json
import os
import re
import subprocess
import sys
import tempfile

CHECKS = []
FAILURES = []


def short(value, limit=400):
    text = repr(value)
    if len(text) > limit:
        return text[:limit] + "...(truncated)"
    return text


def record(name, ok, message=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        suffix = (": " + message) if message else ""
        FAILURES.append(name + suffix)


def invoke(workspace, tmpdir, case_name, request_obj):
    req_path = os.path.join(tmpdir, case_name + "_request.json")
    out_path = os.path.join(tmpdir, case_name + "_plan.json")

    with open(req_path, "w", encoding="utf-8") as f:
        json.dump(request_obj, f, ensure_ascii=False, indent=2)

    env = os.environ.copy()
    env["PYTHONPATH"] = workspace
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "schema_planner",
                "plan",
                "--request",
                req_path,
                "--out",
                out_path,
            ],
            cwd=workspace,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
        )
        code = proc.returncode
        stdout = proc.stdout.decode("utf-8", errors="replace")
        stderr = proc.stderr.decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        code = None
        stdout = ""
        stderr = "TIMEOUT"
    except Exception as exc:
        code = None
        stdout = ""
        stderr = "INVOCATION_ERROR: " + repr(exc)

    exists = os.path.exists(out_path)
    raw = None
    data = None
    parse_error = None
    if exists:
        try:
            with open(out_path, "rb") as f:
                raw = f.read()
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            parse_error = repr(exc)

    return {
        "code": code,
        "stdout": stdout,
        "stderr": stderr,
        "out_path": out_path,
        "exists": exists,
        "raw": raw,
        "data": data,
        "parse_error": parse_error,
    }


def require_success(label, res):
    record(
        label + ": exit code 0",
        res["code"] == 0,
        "code={0}, stderr={1}".format(res["code"], short(res["stderr"])),
    )
    record(
        label + ": output exists",
        res["exists"],
        "output missing",
    )
    record(
        label + ": valid JSON output",
        res["exists"] and res["data"] is not None and res["parse_error"] is None,
        "parse_error={0}, raw={1}".format(
            short(res["parse_error"]), short(res["raw"])
        ),
    )


def require_domain_failure(label, res, error_code):
    record(
        label + ": exit code 2",
        res["code"] == 2,
        "code={0}, stderr={1}".format(res["code"], short(res["stderr"])),
    )
    record(
        label + ": stderr contains " + error_code + ":",
        (error_code + ":") in res["stderr"],
        "stderr={0}".format(short(res["stderr"])),
    )
    record(
        label + ": no output file on failure",
        not res["exists"],
        "unexpected output file: " + res["out_path"],
    )


def nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def nonempty_verification(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return len(value) > 0
    return False


def compute_topological_and_depth(tmap):
    ids = set(tmap.keys())
    deps = {}

    for tid, task in tmap.items():
        raw_deps = task.get("depends_on")
        if not isinstance(raw_deps, list):
            return None, None
        if not all(isinstance(d, str) for d in raw_deps):
            return None, None
        dep_set = set(raw_deps)
        if tid in dep_set:
            return None, None
        if not dep_set.issubset(ids):
            return None, None
        deps[tid] = dep_set

    children = {tid: [] for tid in ids}
    indegree = {}
    for tid in ids:
        indegree[tid] = len(deps[tid])
        for dep in deps[tid]:
            children[dep].append(tid)

    heap = [tid for tid in ids if indegree[tid] == 0]
    heapq.heapify(heap)
    order = []

    while heap:
        tid = heapq.heappop(heap)
        order.append(tid)
        for child in children[tid]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(heap, child)

    if len(order) != len(ids):
        return None, None

    depth = {}
    for tid in order:
        if deps[tid]:
            depth[tid] = 1 + max(depth[d] for d in deps[tid])
        else:
            depth[tid] = 1
    longest = max(depth.values()) if depth else 0
    return order, longest


def is_ancestor(tmap, descendant, ancestor):
    if descendant not in tmap or ancestor not in tmap:
        return False
    stack = list(tmap[descendant].get("depends_on", []))
    seen = set()
    while stack:
        cur = stack.pop()
        if cur == ancestor:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        task = tmap.get(cur)
        if isinstance(task, dict):
            deps = task.get("depends_on", [])
            if isinstance(deps, list):
                stack.extend(deps)
    return False


SUFFIX_PHASE = {
    "create": "expand",
    "add": "expand",
    "add-nullable": "expand",
    "backfill": "migrate",
    "set-not-null": "contract",
    "create-index": "expand",
    "validate-index": "migrate",
    "add-fk-not-valid": "expand",
    "validate-fk": "migrate",
    "remove-code-refs": "migrate",
    "drop-column": "contract",
    "add-new": "expand",
    "dual-write": "migrate",
    "backfill-new": "migrate",
    "switch-reads": "migrate",
    "drop-old": "contract",
}


def check_generic_plan(label, data, expected_database):
    if not isinstance(data, dict):
        record(label + ": top-level object", False, "got " + short(data))
        return

    record(
        label + ": database field",
        data.get("database") == expected_database,
        "expected {0!r}, got {1!r}".format(expected_database, data.get("database")),
    )

    tasks = data.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        record(label + ": nonempty tasks list", False, "tasks=" + short(tasks))
        return
    if not all(isinstance(t, dict) for t in tasks):
        record(label + ": every task is object", False, "tasks=" + short(tasks))
        return
    record(label + ": nonempty tasks list", True)

    required_task_fields = [
        "id",
        "change_id",
        "type",
        "phase",
        "lock_mode",
        "depends_on",
        "statement",
        "down_statement",
        "verification",
    ]

    fields_ok = True
    field_problem = ""
    for idx, task in enumerate(tasks):
        missing = [k for k in required_task_fields if k not in task]
        if missing:
            fields_ok = False
            field_problem = "task {0} missing {1}".format(idx, missing)
            break
    record(label + ": all task fields present", fields_ok, field_problem)

    tmap = {}
    duplicate_ids = []
    bad_ids = []
    for task in tasks:
        tid = task.get("id")
        if not nonempty_text(tid):
            bad_ids.append(tid)
            continue
        if tid in tmap:
            duplicate_ids.append(tid)
        tmap[tid] = task

    record(label + ": task ids nonempty strings", not bad_ids, short(bad_ids))
    record(label + ": task ids unique", not duplicate_ids, short(duplicate_ids))
    record(
        label + ": tasks sorted by id",
        len(tmap) == len(tasks)
        and [t.get("id") for t in tasks] == sorted(t.get("id") for t in tasks),
        "task order=" + short([t.get("id") for t in tasks]),
    )

    enum_ok = True
    enum_problem = ""
    for tid, task in tmap.items():
        if task.get("phase") not in ("expand", "migrate", "contract"):
            enum_ok = False
            enum_problem = "{0} invalid phase {1!r}".format(tid, task.get("phase"))
            break
        if task.get("lock_mode") not in ("none", "short", "exclusive"):
            enum_ok = False
            enum_problem = "{0} invalid lock_mode {1!r}".format(
                tid, task.get("lock_mode")
            )
            break
        if not nonempty_text(task.get("change_id")):
            enum_ok = False
            enum_problem = "{0} invalid change_id".format(tid)
            break
        if not nonempty_text(task.get("type")):
            enum_ok = False
            enum_problem = "{0} invalid type".format(tid)
            break
    record(label + ": valid phase/lock_mode/change_id/type", enum_ok, enum_problem)

    expand_lock_ok = True
    expand_lock_problem = ""
    destructive_ok = True
    destructive_problem = ""
    suffix_ok = True
    suffix_problem = ""
    id_format_ok = True
    id_format_problem = ""

    for tid, task in tmap.items():
        phase = task.get("phase")
        if phase == "expand" and task.get("lock_mode") == "exclusive":
            expand_lock_ok = False
            expand_lock_problem = tid

        parts = tid.split(":")
        if len(parts) != 3:
            id_format_ok = False
            id_format_problem = "id=" + tid
        else:
            if parts[0] != phase or parts[1] != task.get("change_id"):
                id_format_ok = False
                id_format_problem = "id={0}, phase={1}, change_id={2}".format(
                    tid, phase, task.get("change_id")
                )

        suffix = tid.rsplit(":", 1)[-1]
        if suffix in SUFFIX_PHASE and phase != SUFFIX_PHASE[suffix]:
            suffix_ok = False
            suffix_problem = "{0} expected {1}, got {2}".format(
                tid, SUFFIX_PHASE[suffix], phase
            )

        if suffix in ("drop-column", "drop-old") and phase != "contract":
            destructive_ok = False
            destructive_problem = tid

    record(
        label + ": expand never uses exclusive lock",
        expand_lock_ok,
        expand_lock_problem,
    )
    record(
        label + ": destructive drop tasks only in contract",
        destructive_ok,
        destructive_problem,
    )
    record(
        label + ": task ids match phase:change_id:suffix",
        id_format_ok,
        id_format_problem,
    )
    record(
        label + ": task suffix phase assignments",
        suffix_ok,
        suffix_problem,
    )

    statements_ok = True
    statement_problem = ""
    verification_ok = True
    verification_problem = ""
    connection_ok = True
    connection_problem = ""
    connection_re = re.compile(
        r"(?i)(postgres(?:ql)?://|mysql://|mongodb://|redis://|jdbc:|\bhost\s*=|\bport\s*=)"
    )

    for tid, task in tmap.items():
        if not nonempty_text(task.get("statement")):
            statements_ok = False
            statement_problem = tid + " statement"
            break
        if not nonempty_text(task.get("down_statement")):
            statements_ok = False
            statement_problem = tid + " down_statement"
            break

    for tid, task in tmap.items():
        verification = task.get("verification")
        if not nonempty_verification(verification):
            verification_ok = False
            verification_problem = tid
            break
        serialized = verification if isinstance(verification, str) else json.dumps(
            verification, ensure_ascii=False, sort_keys=True
        )
        if connection_re.search(serialized):
            connection_ok = False
            connection_problem = tid + ": " + serialized
            break

    record(
        label + ": statements and down_statements nonempty",
        statements_ok,
        statement_problem,
    )
    record(
        label + ": verification present and nonempty",
        verification_ok,
        verification_problem,
    )
    record(
        label + ": no fabricated connection string in verification",
        connection_ok,
        connection_problem,
    )

    deps_shape_ok = True
    deps_shape_problem = ""
    for tid, task in tmap.items():
        deps = task.get("depends_on")
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            deps_shape_ok = False
            deps_shape_problem = tid + ": " + short(deps)
            break
    record(
        label + ": depends_on arrays are string lists",
        deps_shape_ok,
        deps_shape_problem,
    )

    topo_expected, longest_expected = compute_topological_and_depth(tmap)
    record(
        label + ": dependency graph is valid DAG with known dependencies",
        topo_expected is not None,
        "cycle, self-dependency, unknown dependency, or malformed depends_on",
    )

    topo_output = data.get("topological_order")
    record(
        label + ": topological_order is deterministic lexicographically-minimal Kahn order",
        topo_expected is not None and topo_output == topo_expected,
        "expected {0}, got {1}".format(short(topo_expected), short(topo_output)),
    )

    phases_obj = data.get("phases")
    phases_ok = isinstance(phases_obj, dict)
    phases_problem = "" if phases_ok else "phases=" + short(phases_obj)
    if phases_ok:
        for phase in ("expand", "migrate", "contract"):
            arr = phases_obj.get(phase)
            expected_ids = sorted(
                tid for tid, task in tmap.items() if task.get("phase") == phase
            )
            if not isinstance(arr, list):
                phases_ok = False
                phases_problem = "phase {0} is not array".format(phase)
                break
            if len(arr) != len(expected_ids) or sorted(arr) != expected_ids:
                phases_ok = False
                phases_problem = "phase {0}: expected {1}, got {2}".format(
                    phase, expected_ids, arr
                )
                break
    record(
        label + ": phases partition all task ids correctly",
        phases_ok,
        phases_problem,
    )

    summary = data.get("summary")
    if not isinstance(summary, dict):
        record(label + ": summary object", False, short(summary))
        return

    record(
        label + ": summary.task_count equals tasks length",
        summary.get("task_count") == len(tasks),
        "task_count={0!r}, len={1}".format(summary.get("task_count"), len(tasks)),
    )

    by_phase = summary.get("by_phase")
    by_phase_ok = isinstance(by_phase, dict)
    by_phase_problem = "" if by_phase_ok else "by_phase=" + short(by_phase)
    if by_phase_ok:
        for phase in ("expand", "migrate", "contract"):
            expected_count = sum(
                1 for task in tmap.values() if task.get("phase") == phase
            )
            if by_phase.get(phase) != expected_count:
                by_phase_ok = False
                by_phase_problem = "phase {0}: expected {1}, got {2!r}".format(
                    phase, expected_count, by_phase.get(phase)
                )
                break
    record(
        label + ": summary.by_phase matches task phases",
        by_phase_ok,
        by_phase_problem,
    )

    record(
        label + ": summary.longest_chain_length matches DAG longest path in tasks",
        longest_expected is not None
        and summary.get("longest_chain_length") == longest_expected,
        "expected {0!r}, got {1!r}".format(
            longest_expected, summary.get("longest_chain_length")
        ),
    )


def task_map_from_data(data):
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        return {}
    result = {}
    for task in data["tasks"]:
        if isinstance(task, dict) and isinstance(task.get("id"), str):
            result[task["id"]] = task
    return result


def position_map(data):
    if not isinstance(data, dict) or not isinstance(data.get("topological_order"), list):
        return {}
    result = {}
    for idx, tid in enumerate(data["topological_order"]):
        if isinstance(tid, str):
            result[tid] = idx
    return result


def main():
    if len(sys.argv) != 2:
        record("command line argument", False, "usage: python3 check.py <workspace_dir>")
        return

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        record("workspace directory exists", False, workspace)
        return

    with tempfile.TemporaryDirectory(prefix="schema_planner_check_") as tmpdir:
        # Core acceptance request.
        r1 = {
            "database": "shop",
            "tables": [
                {
                    "name": "orders",
                    "columns": ["id", "amount"],
                    "size_class": "large",
                }
            ],
            "changes": [
                {
                    "id": "c_currency",
                    "type": "add_column",
                    "table": "orders",
                    "column": "currency",
                    "nullable": False,
                    "backfill": "USD",
                },
                {
                    "id": "c_idx",
                    "type": "create_index",
                    "table": "orders",
                    "name": "idx_currency",
                    "columns": ["currency"],
                    "concurrently": True,
                },
                {
                    "id": "c_rename",
                    "type": "rename_column",
                    "table": "orders",
                    "from": "amount",
                    "to": "total",
                },
            ],
        }

        try:
            res1 = invoke(workspace, tmpdir, "r1", r1)
            require_success("r1", res1)

            if res1["data"] is not None:
                check_generic_plan("r1", res1["data"], "shop")
                tmap = task_map_from_data(res1["data"])
                ids = set(tmap.keys())
                expected_ids = {
                    "expand:c_currency:add-nullable",
                    "migrate:c_currency:backfill",
                    "contract:c_currency:set-not-null",
                    "expand:c_idx:create-index",
                    "migrate:c_idx:validate-index",
                    "expand:c_rename:add-new",
                    "migrate:c_rename:dual-write",
                    "migrate:c_rename:backfill-new",
                    "migrate:c_rename:switch-reads",
                    "contract:c_rename:drop-old",
                }
                record(
                    "r1: exact generated task ids",
                    ids == expected_ids
                    and isinstance(res1["data"].get("tasks"), list)
                    and len(res1["data"]["tasks"]) == len(expected_ids),
                    "expected={0}, got={1}".format(
                        sorted(expected_ids), sorted(ids)
                    ),
                )

                add_nullable = "expand:c_currency:add-nullable"
                backfill = "migrate:c_currency:backfill"
                set_not_null = "contract:c_currency:set-not-null"
                create_index = "expand:c_idx:create-index"
                validate_index = "migrate:c_idx:validate-index"

                record(
                    "r1: add-nullable -> backfill dependency",
                    is_ancestor(tmap, backfill, add_nullable),
                    "backfill does not depend on add-nullable",
                )
                record(
                    "r1: backfill -> set-not-null dependency",
                    is_ancestor(tmap, set_not_null, backfill),
                    "set-not-null does not depend on backfill",
                )
                record(
                    "r1: set-not-null phase is contract",
                    tmap.get(set_not_null, {}).get("phase") == "contract",
                    short(tmap.get(set_not_null)),
                )
                record(
                    "r1: create-index depends on currency add-nullable",
                    is_ancestor(tmap, create_index, add_nullable),
                    "create-index missing dependency on add-nullable",
                )
                record(
                    "r1: validate-index depends on create-index",
                    is_ancestor(tmap, validate_index, create_index),
                    "validate-index missing dependency on create-index",
                )

                rename_chain = [
                    "expand:c_rename:add-new",
                    "migrate:c_rename:dual-write",
                    "migrate:c_rename:backfill-new",
                    "migrate:c_rename:switch-reads",
                    "contract:c_rename:drop-old",
                ]
                chain_ok = True
                chain_problem = ""
                for i in range(1, len(rename_chain)):
                    if not is_ancestor(tmap, rename_chain[i], rename_chain[i - 1]):
                        chain_ok = False
                        chain_problem = "{0} does not depend on {1}".format(
                            rename_chain[i], rename_chain[i - 1]
                        )
                        break
                record(
                    "r1: rename five-task chain dependencies",
                    chain_ok,
                    chain_problem,
                )

                positions = position_map(res1["data"])
                record(
                    "r1: currency add-nullable precedes create-index in topological order",
                    add_nullable in positions
                    and create_index in positions
                    and positions[add_nullable] < positions[create_index],
                    "positions=" + short(positions),
                )
            else:
                record(
                    "r1: semantic checks available",
                    False,
                    "no parsed plan",
                )
        except Exception as exc:
            record("r1: unhandled exception", False, repr(exc))

        # Repeated run must be byte-for-byte deterministic.
        try:
            res1_repeat = invoke(workspace, tmpdir, "r1_repeat", r1)
            record(
                "determinism: repeated run exit 0",
                res1_repeat["code"] == 0,
                "code={0}, stderr={1}".format(
                    res1_repeat["code"], short(res1_repeat["stderr"])
                ),
            )
            record(
                "determinism: repeated output byte-identical",
                res1_repeat["exists"]
                and res1["exists"]
                and res1_repeat["raw"] == res1["raw"],
                "outputs differ or missing",
            )
        except Exception as exc:
            record("determinism: unhandled exception", False, repr(exc))

        # Domain error: large-table non-concurrent index.
        try:
            req_blocking = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id"],
                        "size_class": "large",
                    }
                ],
                "changes": [
                    {
                        "id": "c_idx",
                        "type": "create_index",
                        "table": "orders",
                        "name": "idx_id",
                        "columns": ["id"],
                        "concurrently": False,
                    }
                ],
            }
            res = invoke(workspace, tmpdir, "blocking_index", req_blocking)
            require_domain_failure(
                "blocking large index", res, "BLOCKING_INDEX_NOT_ALLOWED"
            )
        except Exception as exc:
            record("blocking large index: unhandled exception", False, repr(exc))

        # Domain error: non-null add_column without backfill.
        try:
            req_missing_backfill = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id"],
                        "size_class": "small",
                    }
                ],
                "changes": [
                    {
                        "id": "c_add",
                        "type": "add_column",
                        "table": "orders",
                        "column": "currency",
                        "nullable": False,
                    }
                ],
            }
            res = invoke(
                workspace, tmpdir, "missing_backfill", req_missing_backfill
            )
            require_domain_failure("missing backfill", res, "MISSING_BACKFILL")
        except Exception as exc:
            record("missing backfill: unhandled exception", False, repr(exc))

        # Domain error: index references unknown column.
        try:
            req_unknown_index_col = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id"],
                        "size_class": "small",
                    }
                ],
                "changes": [
                    {
                        "id": "c_idx",
                        "type": "create_index",
                        "table": "orders",
                        "name": "idx_missing",
                        "columns": ["missing_col"],
                        "concurrently": False,
                    }
                ],
            }
            res = invoke(
                workspace, tmpdir, "unknown_index_column", req_unknown_index_col
            )
            require_domain_failure(
                "unknown index column", res, "UNKNOWN_COLUMN"
            )
        except Exception as exc:
            record("unknown index column: unhandled exception", False, repr(exc))

        # Domain error: reference after drop_column.
        try:
            req_ref_after_drop = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id", "amount"],
                        "size_class": "small",
                    }
                ],
                "changes": [
                    {
                        "id": "c_drop",
                        "type": "drop_column",
                        "table": "orders",
                        "column": "amount",
                    },
                    {
                        "id": "c_idx",
                        "type": "create_index",
                        "table": "orders",
                        "name": "idx_amount_after_drop",
                        "columns": ["amount"],
                        "concurrently": False,
                    },
                ],
            }
            res = invoke(
                workspace, tmpdir, "reference_after_drop", req_ref_after_drop
            )
            require_domain_failure(
                "reference after drop", res, "UNKNOWN_COLUMN"
            )
        except Exception as exc:
            record("reference after drop: unhandled exception", False, repr(exc))

        # Domain error: reference old name after rename.
        try:
            req_ref_old_renamed = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id", "amount"],
                        "size_class": "small",
                    }
                ],
                "changes": [
                    {
                        "id": "c_rn",
                        "type": "rename_column",
                        "table": "orders",
                        "from": "amount",
                        "to": "total",
                    },
                    {
                        "id": "c_idx",
                        "type": "create_index",
                        "table": "orders",
                        "name": "idx_old_amount",
                        "columns": ["amount"],
                        "concurrently": False,
                    },
                ],
            }
            res = invoke(
                workspace, tmpdir, "reference_old_renamed", req_ref_old_renamed
            )
            require_domain_failure(
                "reference old column after rename", res, "UNKNOWN_COLUMN"
            )
        except Exception as exc:
            record(
                "reference old column after rename: unhandled exception",
                False,
                repr(exc),
            )

        # Positive: create_table + FK referencing the newly-created table.
        try:
            req_create_fk = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id", "customer_id"],
                        "size_class": "small",
                    }
                ],
                "changes": [
                    {
                        "id": "c_new_customers",
                        "type": "create_table",
                        "table": "customers",
                        "columns": ["id"],
                    },
                    {
                        "id": "c_fk",
                        "type": "add_foreign_key",
                        "table": "orders",
                        "name": "fk_customer",
                        "columns": ["customer_id"],
                        "ref_table": "customers",
                        "ref_columns": ["id"],
                    },
                ],
            }
            res = invoke(workspace, tmpdir, "create_table_fk", req_create_fk)
            require_success("create_table + FK", res)
            if res["data"] is not None:
                check_generic_plan("create_table + FK", res["data"], "shop")
                tmap = task_map_from_data(res["data"])
                create_task = "expand:c_new_customers:create"
                add_fk = "expand:c_fk:add-fk-not-valid"
                validate_fk = "migrate:c_fk:validate-fk"
                ids = set(tmap.keys())
                expected = {create_task, add_fk, validate_fk}
                record(
                    "create_table + FK: exact task ids",
                    ids == expected and len(res["data"].get("tasks", [])) == 3,
                    "got=" + short(sorted(ids)),
                )
                record(
                    "create_table + FK: add-fk depends on referenced create_table",
                    is_ancestor(tmap, add_fk, create_task),
                    "missing dependency",
                )
                record(
                    "create_table + FK: validate-fk depends on add-fk",
                    is_ancestor(tmap, validate_fk, add_fk),
                    "missing dependency",
                )
                positions = position_map(res["data"])
                record(
                    "create_table + FK: create_table precedes FK tasks",
                    create_task in positions
                    and add_fk in positions
                    and validate_fk in positions
                    and positions[create_task] < positions[add_fk]
                    < positions[validate_fk],
                    "positions=" + short(positions),
                )
            else:
                record(
                    "create_table + FK: semantic checks available",
                    False,
                    "no parsed plan",
                )
        except Exception as exc:
            record("create_table + FK: unhandled exception", False, repr(exc))

        # Positive: index on new name after rename depends on switch-reads.
        try:
            req_rename_then_index = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id", "amount"],
                        "size_class": "large",
                    }
                ],
                "changes": [
                    {
                        "id": "c_rn",
                        "type": "rename_column",
                        "table": "orders",
                        "from": "amount",
                        "to": "total",
                    },
                    {
                        "id": "c_idx",
                        "type": "create_index",
                        "table": "orders",
                        "name": "idx_total",
                        "columns": ["total"],
                        "concurrently": True,
                    },
                ],
            }
            res = invoke(
                workspace, tmpdir, "rename_then_index", req_rename_then_index
            )
            require_success("rename then index", res)
            if res["data"] is not None:
                check_generic_plan("rename then index", res["data"], "shop")
                tmap = task_map_from_data(res["data"])
                switch_reads = "migrate:c_rn:switch-reads"
                create_index = "expand:c_idx:create-index"
                validate_index = "migrate:c_idx:validate-index"
                record(
                    "rename then index: create-index depends on switch-reads",
                    is_ancestor(tmap, create_index, switch_reads),
                    "missing dependency on switch-reads",
                )
                record(
                    "rename then index: validate-index depends on create-index",
                    is_ancestor(tmap, validate_index, create_index),
                    "missing dependency",
                )
                positions = position_map(res["data"])
                record(
                    "rename then index: switch-reads precedes index creation",
                    switch_reads in positions
                    and create_index in positions
                    and positions[switch_reads] < positions[create_index],
                    "positions=" + short(positions),
                )
            else:
                record(
                    "rename then index: semantic checks available",
                    False,
                    "no parsed plan",
                )
        except Exception as exc:
            record("rename then index: unhandled exception", False, repr(exc))

        # Positive: drop_column waits for earlier references to the column.
        try:
            req_drop_after_index = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id", "amount"],
                        "size_class": "small",
                    }
                ],
                "changes": [
                    {
                        "id": "c_idx",
                        "type": "create_index",
                        "table": "orders",
                        "name": "idx_amount",
                        "columns": ["amount"],
                        "concurrently": False,
                    },
                    {
                        "id": "c_drop",
                        "type": "drop_column",
                        "table": "orders",
                        "column": "amount",
                    },
                ],
            }
            res = invoke(
                workspace, tmpdir, "drop_after_index", req_drop_after_index
            )
            require_success("drop after earlier reference", res)
            if res["data"] is not None:
                check_generic_plan(
                    "drop after earlier reference", res["data"], "shop"
                )
                tmap = task_map_from_data(res["data"])
                remove_refs = "migrate:c_drop:remove-code-refs"
                drop_col = "contract:c_drop:drop-column"
                create_index = "expand:c_idx:create-index"
                validate_index = "migrate:c_idx:validate-index"
                ids = set(tmap.keys())
                expected = {
                    create_index,
                    validate_index,
                    remove_refs,
                    drop_col,
                }
                record(
                    "drop after earlier reference: exact task ids",
                    ids == expected and len(res["data"].get("tasks", [])) == 4,
                    "got=" + short(sorted(ids)),
                )
                record(
                    "drop after earlier reference: drop-column depends on remove-code-refs",
                    is_ancestor(tmap, drop_col, remove_refs),
                    "missing dependency",
                )
                record(
                    "drop after earlier reference: drop-column depends on earlier index validation",
                    is_ancestor(tmap, drop_col, validate_index),
                    "drop-column does not wait for validate-index",
                )
                positions = position_map(res["data"])
                record(
                    "drop after earlier reference: validate-index precedes drop-column",
                    validate_index in positions
                    and drop_col in positions
                    and positions[validate_index] < positions[drop_col],
                    "positions=" + short(positions),
                )
            else:
                record(
                    "drop after earlier reference: semantic checks available",
                    False,
                    "no parsed plan",
                )
        except Exception as exc:
            record(
                "drop after earlier reference: unhandled exception",
                False,
                repr(exc),
            )

        # Positive: nullable add produces single add task; small table allows non-concurrent index.
        try:
            req_nullable = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id"],
                        "size_class": "small",
                    }
                ],
                "changes": [
                    {
                        "id": "c_add",
                        "type": "add_column",
                        "table": "orders",
                        "column": "note",
                        "nullable": True,
                    },
                    {
                        "id": "c_idx",
                        "type": "create_index",
                        "table": "orders",
                        "name": "idx_note",
                        "columns": ["note"],
                        "concurrently": False,
                    },
                ],
            }
            res = invoke(workspace, tmpdir, "nullable_small_index", req_nullable)
            require_success("nullable add and small non-concurrent index", res)
            if res["data"] is not None:
                check_generic_plan(
                    "nullable add and small non-concurrent index",
                    res["data"],
                    "shop",
                )
                tmap = task_map_from_data(res["data"])
                add_task = "expand:c_add:add"
                create_index = "expand:c_idx:create-index"
                validate_index = "migrate:c_idx:validate-index"
                ids = set(tmap.keys())
                expected = {add_task, create_index, validate_index}
                record(
                    "nullable add and small non-concurrent index: exact task ids",
                    ids == expected and len(res["data"].get("tasks", [])) == 3,
                    "got=" + short(sorted(ids)),
                )
                record(
                    "nullable add and small non-concurrent index: index depends on added column",
                    is_ancestor(tmap, create_index, add_task),
                    "missing dependency on add",
                )
                record(
                    "nullable add and small non-concurrent index: validate depends on create",
                    is_ancestor(tmap, validate_index, create_index),
                    "missing dependency",
                )
            else:
                record(
                    "nullable add and small non-concurrent index: semantic checks available",
                    False,
                    "no parsed plan",
                )
        except Exception as exc:
            record(
                "nullable add and small non-concurrent index: unhandled exception",
                False,
                repr(exc),
            )

        # Positive: create_table must precede subsequent changes targeting that table.
        try:
            req_create_then_alter = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id"],
                        "size_class": "small",
                    }
                ],
                "changes": [
                    {
                        "id": "c_new_logs",
                        "type": "create_table",
                        "table": "logs",
                        "columns": ["id"],
                    },
                    {
                        "id": "c_add_logs",
                        "type": "add_column",
                        "table": "logs",
                        "column": "message",
                        "nullable": True,
                    },
                ],
            }
            res = invoke(
                workspace, tmpdir, "create_then_alter", req_create_then_alter
            )
            require_success("create_table then alter table", res)
            if res["data"] is not None:
                check_generic_plan(
                    "create_table then alter table", res["data"], "shop"
                )
                tmap = task_map_from_data(res["data"])
                create_task = "expand:c_new_logs:create"
                add_task = "expand:c_add_logs:add"
                ids = set(tmap.keys())
                expected = {create_task, add_task}
                record(
                    "create_table then alter table: exact task ids",
                    ids == expected and len(res["data"].get("tasks", [])) == 2,
                    "got=" + short(sorted(ids)),
                )
                record(
                    "create_table then alter table: later change depends on create_table",
                    is_ancestor(tmap, add_task, create_task),
                    "missing dependency",
                )
            else:
                record(
                    "create_table then alter table: semantic checks available",
                    False,
                    "no parsed plan",
                )
        except Exception as exc:
            record(
                "create_table then alter table: unhandled exception",
                False,
                repr(exc),
            )

        # Domain error: FK references unknown source or referenced column.
        try:
            req_fk_unknown_source = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id"],
                        "size_class": "small",
                    },
                    {
                        "name": "customers",
                        "columns": ["id"],
                        "size_class": "small",
                    },
                ],
                "changes": [
                    {
                        "id": "c_fk",
                        "type": "add_foreign_key",
                        "table": "orders",
                        "name": "fk_customer",
                        "columns": ["missing_source"],
                        "ref_table": "customers",
                        "ref_columns": ["id"],
                    }
                ],
            }
            res = invoke(
                workspace, tmpdir, "fk_unknown_source", req_fk_unknown_source
            )
            require_domain_failure(
                "FK unknown source column", res, "UNKNOWN_COLUMN"
            )
        except Exception as exc:
            record(
                "FK unknown source column: unhandled exception",
                False,
                repr(exc),
            )

        try:
            req_fk_unknown_ref = {
                "database": "shop",
                "tables": [
                    {
                        "name": "orders",
                        "columns": ["id", "customer_id"],
                        "size_class": "small",
                    },
                    {
                        "name": "customers",
                        "columns": ["id"],
                        "size_class": "small",
                    },
                ],
                "changes": [
                    {
                        "id": "c_fk",
                        "type": "add_foreign_key",
                        "table": "orders",
                        "name": "fk_customer",
                        "columns": ["customer_id"],
                        "ref_table": "customers",
                        "ref_columns": ["missing_ref"],
                    }
                ],
            }
            res = invoke(
                workspace, tmpdir, "fk_unknown_ref", req_fk_unknown_ref
            )
            require_domain_failure(
                "FK unknown referenced column", res, "UNKNOWN_COLUMN"
            )
        except Exception as exc:
            record(
                "FK unknown referenced column: unhandled exception",
                False,
                repr(exc),
            )

        # INVALID_REQUEST validation cases.
        base_valid = {
            "database": "shop",
            "tables": [
                {
                    "name": "orders",
                    "columns": ["id"],
                    "size_class": "small",
                }
            ],
            "changes": [
                {
                    "id": "c1",
                    "type": "add_column",
                    "table": "orders",
                    "column": "note",
                    "nullable": True,
                }
            ],
        }

        invalid_cases = {}

        x = copy.deepcopy(base_valid)
        x["database"] = ""
        invalid_cases["empty database"] = x

        x = copy.deepcopy(base_valid)
        x["tables"] = []
        invalid_cases["empty tables"] = x

        x = copy.deepcopy(base_valid)
        x["changes"] = []
        invalid_cases["empty changes"] = x

        x = copy.deepcopy(base_valid)
        x["changes"][0]["id"] = ""
        invalid_cases["invalid empty change id"] = x

        x = copy.deepcopy(base_valid)
        second = {
            "id": "c1",
            "type": "add_column",
            "table": "orders",
            "column": "another_note",
            "nullable": True,
        }
        x["changes"].append(second)
        invalid_cases["duplicate change id"] = x

        x = copy.deepcopy(base_valid)
        x["tables"][0]["name"] = ""
        x["changes"][0]["table"] = ""
        invalid_cases["invalid empty table name"] = x

        x = copy.deepcopy(base_valid)
        x["changes"][0]["column"] = ""
        invalid_cases["invalid empty column name"] = x

        x = copy.deepcopy(base_valid)
        x["changes"][0]["type"] = "unsupported_change"
        invalid_cases["unknown change type"] = x

        for case_name, req_obj in invalid_cases.items():
            try:
                res = invoke(
                    workspace,
                    tmpdir,
                    "invalid_" + re.sub(r"[^a-zA-Z0-9]+", "_", case_name),
                    req_obj,
                )
                require_domain_failure(
                    "INVALID_REQUEST: " + case_name,
                    res,
                    "INVALID_REQUEST",
                )
            except Exception as exc:
                record(
                    "INVALID_REQUEST: "
                    + case_name
                    + ": unhandled exception",
                    False,
                    repr(exc),
                )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        record("script unhandled exception", False, repr(exc))

    all_pass = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {
        "pass": all_pass,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    sys.exit(0 if all_pass else 1)
