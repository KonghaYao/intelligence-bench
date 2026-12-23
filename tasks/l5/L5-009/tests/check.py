import copy
import heapq
import json
import os
import subprocess
import sys
import tempfile


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def nonempty(value):
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) > 0
    return bool(value)


def first_nonempty_line(text):
    for line in (text or "").splitlines():
        s = line.strip()
        if s:
            return s
    return ""


def expected_topological_order(tasks):
    ids = []
    deps = {}
    for task in tasks:
        if not isinstance(task, dict):
            raise ValueError("task is not an object")
        tid = task.get("id")
        if not isinstance(tid, str) or not tid:
            raise ValueError("invalid task id")
        ids.append(tid)

    if len(ids) != len(set(ids)):
        raise ValueError("duplicate task ids")

    id_set = set(ids)
    for task, tid in zip(tasks, ids):
        d = task.get("depends_on")
        if not isinstance(d, list) or any(not isinstance(x, str) for x in d):
            raise ValueError("invalid depends_on for " + tid)
        if len(d) != len(set(d)):
            raise ValueError("duplicate dependency for " + tid)
        unknown = [x for x in d if x not in id_set]
        if unknown:
            raise ValueError("unknown dependency for %s: %r" % (tid, unknown))
        deps[tid] = list(d)

    children = {tid: [] for tid in ids}
    indegree = {tid: len(deps[tid]) for tid in ids}
    for tid in ids:
        for dep in deps[tid]:
            children[dep].append(tid)

    ready = [tid for tid in ids if indegree[tid] == 0]
    heapq.heapify(ready)
    order = []

    while ready:
        cur = heapq.heappop(ready)
        order.append(cur)
        for child in children[cur]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, child)

    if len(order) != len(ids):
        raise ValueError("dependency graph contains a cycle")
    return order


def main():
    checks = []
    failures = []

    def record(name, passed, detail=None):
        passed = bool(passed)
        checks.append({"name": name, "pass": passed})
        if not passed:
            message = name
            if detail:
                message += ": " + str(detail)[:1500]
            failures.append(message)

    def safe_check(name, fn):
        try:
            ok, detail = fn()
        except Exception as exc:
            ok, detail = False, "exception: %r" % (exc,)
        record(name, ok, detail)

    try:
        if len(sys.argv) != 2:
            record("command_line_argument", False, "usage: python3 check.py <workspace_dir>")
            result = {
                "pass": False,
                "checks": checks,
                "failures": failures,
            }
            print(json.dumps(result, ensure_ascii=False))
            return 1

        workspace = os.path.abspath(sys.argv[1])
        if not os.path.isdir(workspace):
            record("workspace_exists", False, "workspace directory does not exist: " + workspace)
            result = {
                "pass": False,
                "checks": checks,
                "failures": failures,
            }
            print(json.dumps(result, ensure_ascii=False))
            return 1

        record("workspace_exists", True)

        def invoke(req_path, out_path):
            cmd = [
                sys.executable,
                "-m",
                "privacy_planner",
                "plan",
                "--request",
                req_path,
                "--out",
                out_path,
            ]
            env = os.environ.copy()
            env["PYTHONPATH"] = workspace
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=workspace,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=40,
                )
                return proc.returncode, proc.stdout or "", proc.stderr or "", None
            except Exception as exc:
                return None, "", "", "%s: %s" % (type(exc).__name__, exc)

        def read_raw(path):
            try:
                with open(path, "rb") as f:
                    return f.read()
            except Exception:
                return None

        def read_json(path):
            raw = read_raw(path)
            if raw is None:
                return None
            try:
                value = json.loads(raw.decode("utf-8"))
                return value if isinstance(value, dict) else None
            except Exception:
                return None

        base_request = {
            "request_id": "DSAR-2026-001",
            "subject_ref": "sha256:demo",
            "deadline_days": 40,
            "stores": [
                {
                    "id": "crm",
                    "service": "crm-service",
                    "owner": "crm-owner",
                    "matched": True,
                    "action": "delete",
                    "legal_hold": False,
                    "retention_remaining_days": 0,
                    "backup_retention_days": 30,
                },
                {
                    "id": "billing",
                    "service": "billing-service",
                    "owner": "billing-owner",
                    "matched": True,
                    "action": "delete",
                    "legal_hold": True,
                    "retention_remaining_days": 9,
                    "backup_retention_days": 5,
                },
                {
                    "id": "analytics",
                    "service": "analytics-service",
                    "owner": "analytics-owner",
                    "matched": True,
                    "action": "redact",
                    "legal_hold": False,
                    "retention_remaining_days": 5,
                    "backup_retention_days": 7,
                },
                {
                    "id": "marketing",
                    "service": "marketing-service",
                    "owner": "marketing-owner",
                    "matched": False,
                    "action": "delete",
                    "legal_hold": False,
                    "retention_remaining_days": 2,
                    "backup_retention_days": 3,
                },
            ],
        }

        with tempfile.TemporaryDirectory(prefix="privacy_planner_check_") as tmp:
            base_req_path = os.path.join(tmp, "request.json")
            base_out1 = os.path.join(tmp, "plan1.json")
            base_out2 = os.path.join(tmp, "plan2.json")
            write_json(base_req_path, base_request)

            rc, stdout, stderr, invoke_error = invoke(base_req_path, base_out1)
            record(
                "positive_plan_exit_0",
                invoke_error is None and rc == 0,
                "error=%r rc=%r stderr=%r" % (invoke_error, rc, stderr[:800]),
            )

            raw1 = read_raw(base_out1)
            record("positive_plan_output_created", raw1 is not None, "output file was not created")
            obj1 = read_json(base_out1)
            record("positive_plan_output_valid_json_object", obj1 is not None)

            if obj1 is not None:
                def check_top_level():
                    errors = []
                    if obj1.get("request_id") != "DSAR-2026-001":
                        errors.append("request_id")
                    if obj1.get("subject_ref") != "sha256:demo":
                        errors.append("subject_ref")
                    if obj1.get("deadline_days") != 40:
                        errors.append("deadline_days")
                    if not isinstance(obj1.get("tasks"), list):
                        errors.append("tasks")
                    if not isinstance(obj1.get("topological_order"), list):
                        errors.append("topological_order")
                    if not isinstance(obj1.get("excluded_store_ids"), list):
                        errors.append("excluded_store_ids")
                    if not isinstance(obj1.get("summary"), dict):
                        errors.append("summary")
                    return not errors, "invalid top-level fields: " + ", ".join(errors)

                safe_check("base_top_level_fields", check_top_level)

                tasks = obj1.get("tasks")
                if isinstance(tasks, list):
                    def check_inventory():
                        ids = []
                        for task in tasks:
                            if not isinstance(task, dict):
                                return False, "non-object task"
                            ids.append(task.get("id"))
                        expected_ids = {
                            "erase:crm",
                            "verify:crm",
                            "backup-expiry:crm",
                            "exception:billing",
                            "verify-exception:billing",
                            "wait-retention:analytics",
                            "erase:analytics",
                            "verify:analytics",
                            "backup-expiry:analytics",
                            "audit:DSAR-2026-001",
                        }
                        if len(tasks) != 10:
                            return False, "task count is %d, expected 10" % len(tasks)
                        if len(ids) != len(set(ids)):
                            return False, "duplicate task ids"
                        if set(ids) != expected_ids:
                            return False, "unexpected task ids: %r" % sorted(x for x in ids if isinstance(x, str))
                        return True, None

                    safe_check("base_task_inventory_count_10", check_inventory)

                    def check_sorted_ids():
                        ids = [task.get("id") for task in tasks if isinstance(task, dict)]
                        return ids == sorted(ids), "tasks are not sorted by id"

                    safe_check("base_tasks_sorted_by_id", check_sorted_ids)

                    def check_task_schema():
                        errors = []
                        required = {
                            "id",
                            "store_id",
                            "kind",
                            "action",
                            "owner",
                            "depends_on",
                            "earliest_day",
                            "acceptance",
                            "evidence",
                        }
                        for index, task in enumerate(tasks):
                            if not isinstance(task, dict):
                                errors.append("task[%d] is not object" % index)
                                continue
                            missing = required - set(task.keys())
                            if missing:
                                errors.append("task[%r] missing %r" % (task.get("id"), sorted(missing)))
                                continue
                            tid = task.get("id")
                            if not isinstance(tid, str) or not tid:
                                errors.append("task[%d] invalid id" % index)
                            if tid == "audit:DSAR-2026-001":
                                if task.get("store_id") != "":
                                    errors.append("audit store_id must be empty string")
                            elif not isinstance(task.get("store_id"), str) or not task.get("store_id"):
                                errors.append("%r invalid store_id" % tid)
                            if not isinstance(task.get("kind"), str) or not task.get("kind"):
                                errors.append("%r invalid kind" % tid)
                            if not isinstance(task.get("action"), str) or not task.get("action"):
                                errors.append("%r invalid action" % tid)
                            if not isinstance(task.get("owner"), str) or not task.get("owner"):
                                errors.append("%r invalid owner" % tid)
                            deps = task.get("depends_on")
                            if not isinstance(deps, list) or any(not isinstance(x, str) for x in deps):
                                errors.append("%r invalid depends_on" % tid)
                            elif len(deps) != len(set(deps)):
                                errors.append("%r duplicate depends_on entries" % tid)
                            earliest = task.get("earliest_day")
                            if type(earliest) is not int or earliest < 1:
                                errors.append("%r invalid earliest_day" % tid)
                            if not nonempty(task.get("acceptance")):
                                errors.append("%r empty acceptance" % tid)
                            if not nonempty(task.get("evidence")):
                                errors.append("%r empty evidence" % tid)
                        return not errors, "; ".join(errors[:20])

                    safe_check("base_task_schema_acceptance_evidence", check_task_schema)

                    index = {}
                    for task in tasks:
                        if isinstance(task, dict) and isinstance(task.get("id"), str):
                            index[task["id"]] = task

                    def deps_equal(task, expected):
                        deps = task.get("depends_on")
                        return (
                            isinstance(deps, list)
                            and len(deps) == len(expected)
                            and all(isinstance(x, str) for x in deps)
                            and set(deps) == set(expected)
                        )

                    def check_crm():
                        errors = []

                        erase = index.get("erase:crm")
                        if not erase:
                            errors.append("missing erase:crm")
                        else:
                            if erase.get("store_id") != "crm":
                                errors.append("erase:crm store_id")
                            if erase.get("kind") != "erase":
                                errors.append("erase:crm kind")
                            if erase.get("action") != "delete":
                                errors.append("erase:crm action")
                            if erase.get("owner") != "crm-owner":
                                errors.append("erase:crm owner")
                            if not deps_equal(erase, []):
                                errors.append("erase:crm depends_on")
                            if erase.get("earliest_day") != 1:
                                errors.append("erase:crm earliest_day")

                        verify = index.get("verify:crm")
                        if not verify:
                            errors.append("missing verify:crm")
                        else:
                            if verify.get("store_id") != "crm":
                                errors.append("verify:crm store_id")
                            if verify.get("kind") != "verify":
                                errors.append("verify:crm kind")
                            if verify.get("owner") != "privacy-qa":
                                errors.append("verify:crm owner")
                            if not deps_equal(verify, ["erase:crm"]):
                                errors.append("verify:crm depends_on")
                            if verify.get("earliest_day") != 2:
                                errors.append("verify:crm earliest_day")

                        backup = index.get("backup-expiry:crm")
                        if not backup:
                            errors.append("missing backup-expiry:crm")
                        else:
                            if backup.get("store_id") != "crm":
                                errors.append("backup-expiry:crm store_id")
                            if backup.get("kind") != "backup":
                                errors.append("backup-expiry:crm kind")
                            if backup.get("owner") != "backup-ops":
                                errors.append("backup-expiry:crm owner")
                            if not deps_equal(backup, ["erase:crm"]):
                                errors.append("backup-expiry:crm depends_on")
                            if backup.get("earliest_day") != 31:
                                errors.append("backup-expiry:crm earliest_day")

                        return not errors, "; ".join(errors)

                    safe_check("base_crm_tasks", check_crm)

                    def check_billing():
                        errors = []
                        billing_ids = [
                            task.get("id")
                            for task in tasks
                            if isinstance(task, dict) and task.get("store_id") == "billing"
                        ]
                        if len(billing_ids) != 2 or set(billing_ids) != {
                            "exception:billing",
                            "verify-exception:billing",
                        }:
                            errors.append("billing task set is %r" % billing_ids)

                        exception = index.get("exception:billing")
                        if not exception:
                            errors.append("missing exception:billing")
                        else:
                            if exception.get("store_id") != "billing":
                                errors.append("exception billing store_id")
                            if exception.get("kind") != "exception":
                                errors.append("exception billing kind")
                            if exception.get("action") != "retain":
                                errors.append("exception billing action")
                            if exception.get("owner") != "legal":
                                errors.append("exception billing owner")
                            if not deps_equal(exception, []):
                                errors.append("exception billing depends_on")
                            if exception.get("earliest_day") != 1:
                                errors.append("exception billing earliest_day")

                        verify_exc = index.get("verify-exception:billing")
                        if not verify_exc:
                            errors.append("missing verify-exception:billing")
                        else:
                            if verify_exc.get("store_id") != "billing":
                                errors.append("verify-exception store_id")
                            if verify_exc.get("owner") != "privacy-qa":
                                errors.append("verify-exception owner")
                            if not deps_equal(verify_exc, ["exception:billing"]):
                                errors.append("verify-exception depends_on")
                            if verify_exc.get("earliest_day") != 2:
                                errors.append("verify-exception earliest_day")

                        return not errors, "; ".join(errors)

                    safe_check("base_billing_legal_hold_tasks", check_billing)

                    def check_analytics():
                        errors = []

                        wait = index.get("wait-retention:analytics")
                        if not wait:
                            errors.append("missing wait-retention:analytics")
                        else:
                            if wait.get("store_id") != "analytics":
                                errors.append("wait store_id")
                            if wait.get("kind") != "wait":
                                errors.append("wait kind")
                            if wait.get("owner") != "privacy-ops":
                                errors.append("wait owner")
                            if not deps_equal(wait, []):
                                errors.append("wait depends_on")
                            if wait.get("earliest_day") != 5:
                                errors.append("wait earliest_day")

                        erase = index.get("erase:analytics")
                        if not erase:
                            errors.append("missing erase:analytics")
                        else:
                            if erase.get("store_id") != "analytics":
                                errors.append("erase analytics store_id")
                            if erase.get("kind") != "erase":
                                errors.append("erase analytics kind")
                            if erase.get("action") != "redact":
                                errors.append("erase analytics action")
                            if erase.get("owner") != "analytics-owner":
                                errors.append("erase analytics owner")
                            if not deps_equal(erase, ["wait-retention:analytics"]):
                                errors.append("erase analytics depends_on")
                            if erase.get("earliest_day") != 6:
                                errors.append("erase analytics earliest_day")

                        verify = index.get("verify:analytics")
                        if not verify:
                            errors.append("missing verify:analytics")
                        else:
                            if verify.get("store_id") != "analytics":
                                errors.append("verify analytics store_id")
                            if verify.get("kind") != "verify":
                                errors.append("verify analytics kind")
                            if verify.get("owner") != "privacy-qa":
                                errors.append("verify analytics owner")
                            if not deps_equal(verify, ["erase:analytics"]):
                                errors.append("verify analytics depends_on")
                            if verify.get("earliest_day") != 7:
                                errors.append("verify analytics earliest_day")

                        backup = index.get("backup-expiry:analytics")
                        if not backup:
                            errors.append("missing backup-expiry:analytics")
                        else:
                            if backup.get("store_id") != "analytics":
                                errors.append("backup analytics store_id")
                            if backup.get("kind") != "backup":
                                errors.append("backup analytics kind")
                            if backup.get("owner") != "backup-ops":
                                errors.append("backup analytics owner")
                            if not deps_equal(backup, ["erase:analytics"]):
                                errors.append("backup analytics depends_on")
                            if backup.get("earliest_day") != 13:
                                errors.append("backup analytics earliest_day")

                        return not errors, "; ".join(errors)

                    safe_check("base_analytics_retention_redact_tasks", check_analytics)

                    def check_audit():
                        errors = []
                        audit = index.get("audit:DSAR-2026-001")
                        if not audit:
                            return False, "missing audit:DSAR-2026-001"
                        expected_deps = [
                            "verify:crm",
                            "backup-expiry:crm",
                            "verify-exception:billing",
                            "verify:analytics",
                            "backup-expiry:analytics",
                        ]
                        if audit.get("store_id") != "":
                            errors.append("audit store_id must be empty string")
                        if audit.get("kind") != "audit":
                            errors.append("audit kind")
                        if audit.get("owner") != "privacy-officer":
                            errors.append("audit owner")
                        if not deps_equal(audit, expected_deps):
                            errors.append("audit depends_on is %r" % (audit.get("depends_on"),))
                        if audit.get("earliest_day") != 32:
                            errors.append("audit earliest_day is %r" % (audit.get("earliest_day"),))
                        return not errors, "; ".join(errors)

                    safe_check("base_audit_aggregation_task", check_audit)

                    def check_evidence():
                        errors = []
                        for tid, store_id in [
                            ("erase:crm", "crm"),
                            ("erase:analytics", "analytics"),
                        ]:
                            task = index.get(tid)
                            if not task:
                                errors.append("missing " + tid)
                                continue
                            try:
                                evidence_text = json.dumps(
                                    task.get("evidence"),
                                    ensure_ascii=False,
                                    sort_keys=True,
                                )
                            except Exception as exc:
                                errors.append("evidence serialization failed for %s: %r" % (tid, exc))
                                continue
                            if "DSAR-2026-001" not in evidence_text:
                                errors.append("%s evidence lacks request_id" % tid)
                            if store_id not in evidence_text:
                                errors.append("%s evidence lacks store reference" % tid)
                        return not errors, "; ".join(errors)

                    safe_check("erase_evidence_contains_request_and_store_reference", check_evidence)

                    def check_summary_and_excluded():
                        errors = []
                        if obj1.get("excluded_store_ids") != ["marketing"]:
                            errors.append(
                                "excluded_store_ids is %r" % (obj1.get("excluded_store_ids"),)
                            )
                        summary = obj1.get("summary")
                        if not isinstance(summary, dict):
                            return False, "summary is not an object"

                        count_fields = {
                            "matched_store_count": 3,
                            "erase_store_count": 2,
                            "exception_store_count": 1,
                            "deferred_store_count": 1,
                            "estimated_closure_day": 32,
                        }
                        for field, expected in count_fields.items():
                            value = summary.get(field)
                            if type(value) is not int or value != expected:
                                errors.append("%s is %r, expected %d" % (field, value, expected))
                        if summary.get("deadline_met") is not True:
                            errors.append("deadline_met must be true")
                        if summary.get("requires_manual_review") is not True:
                            errors.append("requires_manual_review must be true")
                        return not errors, "; ".join(errors)

                    safe_check("base_summary_and_excluded_store_ids", check_summary_and_excluded)

                    def check_topological():
                        expected = expected_topological_order(tasks)
                        actual = obj1.get("topological_order")
                        if actual != expected:
                            return False, "actual=%r expected=%r" % (actual, expected)
                        return True, None

                    safe_check("base_topological_order_lexicographically_min_ready", check_topological)

                else:
                    record("base_task_inventory_count_10", False, "tasks is not an array")

                def check_repeat():
                    rc_rep, _, stderr_rep, err_rep = invoke(base_req_path, base_out2)
                    raw_rep = read_raw(base_out2)
                    if err_rep is not None or rc_rep != 0:
                        return False, "repeat run failed: rc=%r error=%r stderr=%r" % (
                            rc_rep,
                            err_rep,
                            stderr_rep[:500],
                        )
                    if raw_rep is None:
                        return False, "repeat output was not created"
                    if raw1 is None:
                        return False, "first output was not available"
                    if raw_rep != raw1:
                        return False, "two runs produced different bytes"
                    return True, None

                safe_check("repeat_run_byte_identical", check_repeat)

                def check_deadline_20():
                    req20 = copy.deepcopy(base_request)
                    req20["deadline_days"] = 20
                    req_path = os.path.join(tmp, "request_deadline20.json")
                    out_path = os.path.join(tmp, "plan_deadline20.json")
                    write_json(req_path, req20)
                    rc20, _, stderr20, err20 = invoke(req_path, out_path)
                    obj20 = read_json(out_path)
                    if err20 is not None or rc20 != 0:
                        return False, "deadline 20 failed: rc=%r error=%r stderr=%r" % (
                            rc20,
                            err20,
                            stderr20[:500],
                        )
                    if obj20 is None:
                        return False, "deadline 20 output missing or invalid JSON"
                    errors = []
                    if obj20.get("deadline_days") != 20:
                        errors.append("top-level deadline_days")
                    summary = obj20.get("summary")
                    if not isinstance(summary, dict):
                        errors.append("summary missing")
                    else:
                        if summary.get("estimated_closure_day") != 32:
                            errors.append("estimated_closure_day")
                        if summary.get("deadline_met") is not False:
                            errors.append("deadline_met must be false")
                    if len(obj20.get("tasks", [])) != 10:
                        errors.append("task count changed")
                    return not errors, "; ".join(errors)

                safe_check("deadline_20_still_outputs_plan_and_deadline_met_false", check_deadline_20)

            boundary_request = {
                "request_id": "BOUND-001",
                "subject_ref": "opaque:boundary",
                "deadline_days": 3,
                "stores": [
                    {
                        "id": "zeta",
                        "service": "zeta-service",
                        "owner": "zeta-owner",
                        "matched": False,
                        "action": "delete",
                        "legal_hold": False,
                        "retention_remaining_days": 7,
                        "backup_retention_days": 9,
                    },
                    {
                        "id": "alpha",
                        "service": "alpha-service",
                        "owner": "alpha-owner",
                        "matched": True,
                        "action": "anonymize",
                        "legal_hold": False,
                        "retention_remaining_days": 0,
                        "backup_retention_days": 0,
                    },
                    {
                        "id": "aaa",
                        "service": "aaa-service",
                        "owner": "aaa-owner",
                        "matched": False,
                        "action": "redact",
                        "legal_hold": False,
                        "retention_remaining_days": 0,
                        "backup_retention_days": 0,
                    },
                ],
            }
            boundary_req_path = os.path.join(tmp, "request_boundary.json")
            boundary_out = os.path.join(tmp, "plan_boundary.json")
            write_json(boundary_req_path, boundary_request)
            brc, _, bstderr, berr = invoke(boundary_req_path, boundary_out)
            bobj = read_json(boundary_out)

            def check_boundary_output():
                if berr is not None or brc != 0:
                    return False, "boundary run failed: rc=%r error=%r stderr=%r" % (
                        brc,
                        berr,
                        bstderr[:500],
                    )
                if bobj is None:
                    return False, "boundary output missing or invalid JSON"
                return True, None

            safe_check("boundary_backup_zero_and_deadline_equality_exit_output", check_boundary_output)

            if bobj is not None:
                def check_boundary_semantics():
                    errors = []
                    btasks = bobj.get("tasks")
                    if not isinstance(btasks, list):
                        return False, "tasks is not an array"
                    if len(btasks) != 4:
                        errors.append("task count is %d, expected 4" % len(btasks))
                    bidx = {
                        task.get("id"): task
                        for task in btasks
                        if isinstance(task, dict) and isinstance(task.get("id"), str)
                    }
                    expected_ids = {
                        "erase:alpha",
                        "verify:alpha",
                        "backup-expiry:alpha",
                        "audit:BOUND-001",
                    }
                    if set(bidx) != expected_ids:
                        errors.append("unexpected boundary task ids %r" % sorted(bidx))

                    erase = bidx.get("erase:alpha")
                    verify = bidx.get("verify:alpha")
                    backup = bidx.get("backup-expiry:alpha")
                    audit = bidx.get("audit:BOUND-001")

                    if not erase or erase.get("earliest_day") != 1:
                        errors.append("erase:alpha earliest_day")
                    if not erase or erase.get("action") != "anonymize":
                        errors.append("erase:alpha action")
                    if not verify or verify.get("earliest_day") != 2:
                        errors.append("verify:alpha earliest_day")
                    if not verify or verify.get("depends_on") != ["erase:alpha"]:
                        errors.append("verify:alpha depends_on")
                    if not backup or backup.get("earliest_day") != 2:
                        errors.append(
                            "backup-expiry:alpha earliest_day must use max(1, backup_retention_days)"
                        )
                    if not backup or backup.get("depends_on") != ["erase:alpha"]:
                        errors.append("backup-expiry:alpha depends_on")
                    if not audit:
                        errors.append("missing audit:BOUND-001")
                    else:
                        deps = audit.get("depends_on")
                        if not isinstance(deps, list) or set(deps) != {
                            "verify:alpha",
                            "backup-expiry:alpha",
                        } or len(deps) != 2:
                            errors.append("audit depends_on")
                        if audit.get("earliest_day") != 3:
                            errors.append("audit earliest_day")

                    if bobj.get("excluded_store_ids") != ["aaa", "zeta"]:
                        errors.append(
                            "excluded_store_ids is %r" % (bobj.get("excluded_store_ids"),)
                        )
                    summary = bobj.get("summary")
                    if not isinstance(summary, dict):
                        errors.append("summary missing")
                    else:
                        expected_counts = {
                            "matched_store_count": 1,
                            "erase_store_count": 1,
                            "exception_store_count": 0,
                            "deferred_store_count": 0,
                            "estimated_closure_day": 3,
                        }
                        for field, expected in expected_counts.items():
                            if type(summary.get(field)) is not int or summary.get(field) != expected:
                                errors.append("%s is %r" % (field, summary.get(field)))
                        if summary.get("deadline_met") is not True:
                            errors.append("deadline_met should be true at equality")
                        if summary.get("requires_manual_review") is not False:
                            errors.append("requires_manual_review should be false without legal hold")
                    return not errors, "; ".join(errors)

                safe_check("boundary_zero_backup_equality_excluded_sort_and_summary", check_boundary_semantics)

            def check_error_case(label, request_obj, expected_code):
                tag = label.replace(" ", "_").replace(":", "_").replace("/", "_")
                req_path = os.path.join(tmp, "req_" + tag + ".json")
                out_path = os.path.join(tmp, "out_" + tag + ".json")
                write_json(req_path, request_obj)
                try:
                    if os.path.exists(out_path):
                        os.remove(out_path)
                except Exception:
                    pass
                erc, _, estderr, eerr = invoke(req_path, out_path)
                first = first_nonempty_line(estderr)
                prefix_ok = first.startswith(expected_code + ":")
                no_output = not os.path.exists(out_path)
                ok = (
                    eerr is None
                    and erc == 2
                    and prefix_ok
                    and no_output
                )
                detail = "rc=%r first_stderr=%r error=%r output_exists=%r" % (
                    erc,
                    first,
                    eerr,
                    not no_output,
                )
                record(label, ok, detail)

            no_match_request = copy.deepcopy(base_request)
            for store in no_match_request["stores"]:
                store["matched"] = False
            check_error_case("error_no_matches", no_match_request, "NO_MATCHES")

            duplicate_request = copy.deepcopy(base_request)
            duplicate_store = copy.deepcopy(duplicate_request["stores"][0])
            duplicate_request["stores"].append(duplicate_store)
            check_error_case("error_duplicate_store_id", duplicate_request, "DUPLICATE_STORE")

            unknown_action_request = copy.deepcopy(base_request)
            unknown_action_request["stores"][0]["action"] = "purge"
            check_error_case("error_unknown_action", unknown_action_request, "INVALID_REQUEST")

            variants = []

            r = copy.deepcopy(base_request)
            r["request_id"] = ""
            variants.append(("invalid_empty_request_id", r))

            r = copy.deepcopy(base_request)
            r["deadline_days"] = 0
            variants.append(("invalid_deadline_zero", r))

            r = copy.deepcopy(base_request)
            r["deadline_days"] = True
            variants.append(("invalid_deadline_bool", r))

            r = copy.deepcopy(base_request)
            del r["subject_ref"]
            variants.append(("invalid_missing_subject_ref", r))

            r = copy.deepcopy(base_request)
            r["stores"] = []
            variants.append(("invalid_empty_stores", r))

            r = copy.deepcopy(base_request)
            r["stores"][0]["matched"] = "yes"
            variants.append(("invalid_matched_not_bool", r))

            r = copy.deepcopy(base_request)
            r["stores"][0]["retention_remaining_days"] = -1
            variants.append(("invalid_negative_retention", r))

            r = copy.deepcopy(base_request)
            r["stores"][0]["backup_retention_days"] = -1
            variants.append(("invalid_negative_backup_retention", r))

            r = copy.deepcopy(base_request)
            del r["stores"][0]["owner"]
            variants.append(("invalid_missing_owner", r))

            r = copy.deepcopy(base_request)
            r["stores"][0]["legal_hold"] = 0
            variants.append(("invalid_legal_hold_not_bool", r))

            r = copy.deepcopy(base_request)
            r["stores"][0]["retention_remaining_days"] = 1.5
            variants.append(("invalid_non_integer_retention", r))

            for label, variant in variants:
                check_error_case(label, variant, "INVALID_REQUEST")

    except Exception as exc:
        record("suite_unexpected_exception", False, "%s: %s" % (type(exc).__name__, exc))

    overall_pass = bool(checks) and all(item["pass"] for item in checks) and not failures
    result = {
        "pass": overall_pass,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if overall_pass else 1


if __name__ == "__main__":
    sys.exit(main())
