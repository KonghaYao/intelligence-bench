import sys
sys.dont_write_bytecode = True

import io
import os
import json
import copy
import tempfile
import subprocess
import contextlib
import importlib
from collections import Counter


def _emit(checks, failures):
    payload = {
        "pass": len(failures) == 0,
        "checks": checks,
        "failures": failures,
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    raise SystemExit(0 if payload["pass"] else 1)


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _walk(obj):
    yield obj
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _walk(value)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            yield from _walk(value)


def _contains_scalar(obj, target):
    if obj == target and not isinstance(obj, (dict, list, tuple)):
        return True
    if isinstance(obj, dict):
        return any(_contains_scalar(v, target) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_scalar(v, target) for v in obj)
    return False


def _contains_token(obj, token):
    for item in _walk(obj):
        if isinstance(item, str) and item == token:
            return True
    return False


def _has_location(obj, file_name, rule, line):
    for item in _walk(obj):
        if isinstance(item, dict):
            if (
                item.get("file") == file_name
                and item.get("rule") == rule
                and item.get("line") == line
            ):
                return True
        elif isinstance(item, str):
            if file_name in item and rule in item and str(line) in item:
                return True
    return False


def _matching_location_dicts(obj, file_name, rule, line):
    result = []
    for item in _walk(obj):
        if (
            isinstance(item, dict)
            and item.get("file") == file_name
            and item.get("rule") == rule
            and item.get("line") == line
        ):
            result.append(item)
    return result


def _task_id_from_call_task(task):
    if isinstance(task, dict):
        if "id" in task:
            return task["id"]
        if "task_id" in task:
            return task["task_id"]
    return None


def _reverse_dict_keys(obj):
    if isinstance(obj, dict):
        return {
            key: _reverse_dict_keys(value)
            for key, value in reversed(list(obj.items()))
        }
    if isinstance(obj, list):
        return [_reverse_dict_keys(value) for value in obj]
    return obj


def _make_case(change_id, revision, reviewers, tasks):
    files = sorted({task["file"] for task in tasks})
    return {
        "change": {
            "id": change_id,
            "base_revision": revision,
            "files": files,
        },
        "reviewers": reviewers,
        "tasks": tasks,
    }


def _finding(rule, line, severity, evidence):
    return {
        "rule": rule,
        "line": line,
        "severity": severity,
        "evidence": evidence,
    }


def _ok(revision, findings=None):
    return {
        "status": "ok",
        "revision": revision,
        "findings": [] if findings is None else findings,
    }


def _failed(message="injected failure"):
    return {"status": "failed", "error": message}


def _make_dispatch(handler):
    calls = []
    counts = {}

    def dispatch(task, reviewer_id):
        task_id = _task_id_from_call_task(task)
        counts[task_id] = counts.get(task_id, 0) + 1
        attempt = counts[task_id]
        recorded_task = copy.deepcopy(task)
        calls.append(
            {
                "task_id": task_id,
                "reviewer": reviewer_id,
                "attempt": attempt,
                "task": recorded_task,
            }
        )
        response = handler(recorded_task, reviewer_id, attempt, task_id)
        if response is None:
            raise RuntimeError("scripted dispatch handler returned None")
        return copy.deepcopy(response)

    return dispatch, calls


def _validate_report(report, case):
    _require(isinstance(report, dict), "report must be a dict")

    required_keys = [
        "change_id",
        "base_revision",
        "dispatches",
        "merged_findings",
        "conflicts",
        "unresolved_conflicts",
        "unresolved_tasks",
        "stale_results",
        "invalid_findings",
        "gate_status",
    ]
    for key in required_keys:
        _require(key in report, f"report missing required key {key!r}")

    _require(
        report["change_id"] == case["change"]["id"],
        f"change_id mismatch: {report['change_id']!r}",
    )
    _require(
        report["base_revision"] == case["change"]["base_revision"],
        f"base_revision mismatch: {report['base_revision']!r}",
    )
    _require(
        report["gate_status"] in {"blocked", "changes_requested", "approved"},
        f"invalid gate_status {report['gate_status']!r}",
    )

    list_keys = [
        "dispatches",
        "merged_findings",
        "conflicts",
        "unresolved_conflicts",
        "unresolved_tasks",
        "stale_results",
        "invalid_findings",
    ]
    for key in list_keys:
        _require(isinstance(report[key], list), f"{key} must be a list")

    for index, entry in enumerate(report["dispatches"]):
        _require(isinstance(entry, dict), f"dispatch[{index}] must be a dict")
        for key in ("task_id", "reviewer", "attempt", "outcome"):
            _require(key in entry, f"dispatch[{index}] missing {key!r}")
        _require(
            isinstance(entry["task_id"], str),
            f"dispatch[{index}].task_id must be a string",
        )
        _require(
            isinstance(entry["reviewer"], str),
            f"dispatch[{index}].reviewer must be a string",
        )

    for index, finding in enumerate(report["merged_findings"]):
        _require(isinstance(finding, dict), f"merged_findings[{index}] must be a dict")
        for key in ("file", "rule", "line", "severity", "supporters", "evidence"):
            _require(
                key in finding,
                f"merged_findings[{index}] missing {key!r}",
            )
        _require(
            finding["severity"] in {"block", "warn", "info"},
            f"merged_findings[{index}] has invalid severity {finding['severity']!r}",
        )
        supporters = finding["supporters"]
        _require(
            isinstance(supporters, list),
            f"merged_findings[{index}].supporters must be a list",
        )
        _require(
            supporters == sorted(supporters),
            f"merged_findings[{index}].supporters is not stably sorted",
        )


def _assert_dispatch_accounting(report, calls):
    expected = Counter()
    for call in calls:
        expected[(call["task_id"], call["reviewer"])] += 1

    actual = Counter()
    for entry in report["dispatches"]:
        actual[(entry["task_id"], entry["reviewer"])] += 1

    _require(
        actual == expected,
        f"dispatch accounting mismatch: calls={dict(expected)!r}, report={dict(actual)!r}",
    )


def _assert_roles(calls, case, tie_role=None):
    task_roles = {
        task["id"]: task["required_role"]
        for task in case["tasks"]
    }
    reviewer_roles = {
        reviewer["id"]: set(reviewer.get("roles", []))
        for reviewer in case["reviewers"]
    }

    for call in calls:
        reviewer = call["reviewer"]
        task_id = call["task_id"]
        _require(reviewer in reviewer_roles, f"unknown reviewer dispatched: {reviewer!r}")

        if isinstance(task_id, str) and task_id.startswith("tie:"):
            _require(tie_role is not None, f"unexpected arbitration dispatch {task_id!r}")
            required_role = tie_role
        else:
            _require(task_id in task_roles, f"unknown task dispatched: {task_id!r}")
            required_role = task_roles[task_id]

        _require(
            required_role in reviewer_roles[reviewer],
            f"reviewer {reviewer!r} lacks required role {required_role!r} for {task_id!r}",
        )


def _merged_at(report, file_name, rule, line):
    result = []
    for finding in report["merged_findings"]:
        if (
            finding.get("file") == file_name
            and finding.get("rule") == rule
            and finding.get("line") == line
        ):
            result.append(finding)
    return result


def main():
    checks = []
    failures = []
    coordinate = None
    workspace = None
    temp_dir_holder = None

    def record(name, func):
        try:
            func()
        except Exception as exc:
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
            checks.append({"name": name, "pass": False})
        else:
            checks.append({"name": name, "pass": True})

    if len(sys.argv) != 2:
        failures.append("usage: expected exactly one argument <workspace_dir>")
        checks.append({"name": "command_line_argument", "pass": False})
        _emit(checks, failures)

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        failures.append(f"workspace directory does not exist: {workspace}")
        checks.append({"name": "workspace_exists", "pass": False})
        _emit(checks, failures)

    tmp_context = tempfile.TemporaryDirectory(prefix="review_coordinator_check_")
    temp_dir_holder = tmp_context
    temp_root = tmp_context.name
    inputs_dir = os.path.join(temp_root, "inputs")
    outputs_dir = os.path.join(temp_root, "outputs")
    os.makedirs(inputs_dir, exist_ok=True)
    os.makedirs(outputs_dir, exist_ok=True)

    def import_target():
        nonlocal coordinate
        sys.path.insert(0, workspace)
        captured_out = io.StringIO()
        captured_err = io.StringIO()
        with contextlib.redirect_stdout(captured_out), contextlib.redirect_stderr(captured_err):
            module = importlib.import_module("review_coordinator")

        module_file = getattr(module, "__file__", None)
        _require(module_file is not None, "review_coordinator.__file__ is missing")
        resolved_workspace = os.path.realpath(workspace)
        resolved_module = os.path.realpath(module_file)
        _require(
            os.path.commonpath([resolved_workspace, resolved_module]) == resolved_workspace,
            f"imported module is outside workspace: {resolved_module}",
        )

        candidate = getattr(module, "coordinate", None)
        _require(callable(candidate), "review_coordinator.coordinate is missing or not callable")
        coordinate = candidate

    record("import_review_coordinator", import_target)

    def execute_case(case, handler):
        dispatch, calls = _make_dispatch(handler)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            report = coordinate(copy.deepcopy(case), dispatch)
        _validate_report(report, case)
        _assert_dispatch_accounting(report, calls)
        return report, calls

    def test_duplicate_merge_supporters():
        reviewers = [
            {"id": "a_unqualified", "roles": ["other"]},
            {"id": "r1", "roles": ["security"]},
            {"id": "r2", "roles": ["security"]},
        ]
        tasks = [
            {
                "id": "t2",
                "file": "a.py",
                "required_role": "security",
                "priority": 2,
            },
            {
                "id": "t1",
                "file": "a.py",
                "required_role": "security",
                "priority": 1,
            },
        ]
        case = _make_case("C-duplicate", "rev1", reviewers, tasks)
        shared = _finding("R1", 10, "block", "same evidence")

        def handler(task, reviewer, attempt, task_id):
            return _ok("rev1", [copy.deepcopy(shared)])

        report, calls = execute_case(case, handler)
        _assert_roles(calls, case)

        _require(len(calls) == 2, f"expected 2 dispatches, got {len(calls)}")
        _require(
            [call["task_id"] for call in calls] == ["t1", "t2"],
            f"task dispatch order is wrong: {[call['task_id'] for call in calls]!r}",
        )
        _require(
            [call["reviewer"] for call in calls] == ["r1", "r2"],
            f"reviewer assignment is wrong: {[call['reviewer'] for call in calls]!r}",
        )
        _require(len(report["merged_findings"]) == 1, "duplicate finding was not merged")
        merged = report["merged_findings"][0]
        _require(merged["file"] == "a.py", "merged finding file mismatch")
        _require(merged["rule"] == "R1", "merged finding rule mismatch")
        _require(merged["line"] == 10, "merged finding line mismatch")
        _require(merged["severity"] == "block", "merged finding severity mismatch")
        _require(merged["evidence"] == "same evidence", "merged finding evidence mismatch")
        _require(
            merged["supporters"] == ["r1", "r2"],
            f"supporters mismatch: {merged['supporters']!r}",
        )
        _require(report["conflicts"] == [], "unexpected conflicts")
        _require(report["unresolved_conflicts"] == [], "unexpected unresolved conflicts")
        _require(report["unresolved_tasks"] == [], "unexpected unresolved tasks")
        _require(report["gate_status"] == "changes_requested", "wrong gate status")

    def test_retry_after_failure():
        reviewers = [
            {"id": "a_unqualified", "roles": ["other"]},
            {"id": "r1", "roles": ["security"]},
            {"id": "r2", "roles": ["security"]},
            {"id": "r3", "roles": ["security"]},
        ]
        tasks = [
            {
                "id": "t1",
                "file": "a.py",
                "required_role": "security",
                "priority": 1,
            }
        ]
        case = _make_case("C-retry", "rev1", reviewers, tasks)

        def handler(task, reviewer, attempt, task_id):
            if reviewer == "r1":
                return _failed("first reviewer failed")
            return _ok("rev1", [_finding("R2", 7, "block", "retry evidence")])

        report, calls = execute_case(case, handler)
        _assert_roles(calls, case)

        _require(len(calls) == 2, f"expected 2 dispatches, got {len(calls)}")
        _require(calls[0]["reviewer"] == "r1", "first dispatch should choose r1")
        _require(calls[1]["reviewer"] != calls[0]["reviewer"], "retry reused same reviewer")
        _require(calls[1]["reviewer"] == "r2", f"retry reviewer should be r2, got {calls[1]['reviewer']!r}")
        _require(len(report["merged_findings"]) == 1, "successful retry finding was not merged")
        _require(report["merged_findings"][0]["rule"] == "R2", "retry finding content mismatch")
        _require(report["unresolved_tasks"] == [], "successful retry left unresolved task")
        _require(report["gate_status"] == "changes_requested", "wrong gate status")

        attempts = sorted(
            entry["attempt"]
            for entry in report["dispatches"]
            if entry["task_id"] == "t1"
        )
        _require(attempts == [1, 2], f"attempts should be [1, 2], got {attempts!r}")

    def test_stale_retry_and_unresolved():
        reviewers = [
            {"id": "a_unqualified", "roles": ["other"]},
            {"id": "r1", "roles": ["security"]},
            {"id": "r2", "roles": ["security"]},
            {"id": "r3", "roles": ["security"]},
        ]
        tasks = [
            {
                "id": "t1",
                "file": "a.py",
                "required_role": "security",
                "priority": 1,
            }
        ]
        case = _make_case("C-stale", "rev-base", reviewers, tasks)

        def handler(task, reviewer, attempt, task_id):
            return _ok("rev-old", [_finding("Rstale", 20, "block", "must not merge")])

        report, calls = execute_case(case, handler)
        _assert_roles(calls, case)

        _require(len(calls) == 2, f"stale retry should make exactly 2 calls, got {len(calls)}")
        _require(calls[0]["reviewer"] != calls[1]["reviewer"], "stale retry used same reviewer")
        _require(report["merged_findings"] == [], "stale findings were merged")
        _require(len(report["stale_results"]) == 2, "both stale results must be recorded")
        _require(_contains_scalar(report["stale_results"], "t1"), "stale_results missing task id")
        _require(_contains_scalar(report["unresolved_tasks"], "t1"), "unresolved_tasks missing t1")
        _require(report["gate_status"] == "blocked", "stale-unresolved task must block gate")

    def test_second_failure_unresolved():
        reviewers = [
            {"id": "r1", "roles": ["security"]},
            {"id": "r2", "roles": ["security"]},
            {"id": "r3", "roles": ["security"]},
        ]
        tasks = [
            {
                "id": "tf",
                "file": "a.py",
                "required_role": "security",
                "priority": 1,
            }
        ]
        case = _make_case("C-fail-twice", "rev1", reviewers, tasks)

        def handler(task, reviewer, attempt, task_id):
            return _failed(f"failure {attempt}")

        report, calls = execute_case(case, handler)
        _assert_roles(calls, case)

        _require(len(calls) == 2, f"task must stop after 2 attempts, got {len(calls)} calls")
        _require(calls[0]["reviewer"] != calls[1]["reviewer"], "retry used same reviewer")
        _require(_contains_scalar(report["unresolved_tasks"], "tf"), "tf not in unresolved_tasks")
        _require(report["stale_results"] == [], "failed results must not be stale_results")
        _require(report["gate_status"] == "blocked", "unresolved task must block gate")

    def test_no_alternative_reviewer():
        reviewers = [
            {"id": "a_unqualified", "roles": ["other"]},
            {"id": "r1", "roles": ["security"]},
        ]
        tasks = [
            {
                "id": "t-only",
                "file": "a.py",
                "required_role": "security",
                "priority": 1,
            }
        ]
        case = _make_case("C-no-alternative", "rev1", reviewers, tasks)

        def handler(task, reviewer, attempt, task_id):
            return _failed("only qualified reviewer failed")

        report, calls = execute_case(case, handler)
        _assert_roles(calls, case)

        _require(len(calls) == 1, "must not redispatch to same/unqualified reviewer")
        _require(
            _contains_scalar(report["unresolved_tasks"], "t-only"),
            "t-only missing from unresolved_tasks",
        )
        _require(report["gate_status"] == "blocked", "unresolved task must block gate")

    def build_conflict_case(change_id, include_third=True):
        reviewers = [
            {"id": "a_unqualified", "roles": ["other"]},
            {"id": "b", "roles": ["security"]},
            {"id": "c", "roles": ["security"]},
        ]
        if include_third:
            reviewers.append({"id": "d", "roles": ["security"]})
        tasks = [
            {
                "id": "t2",
                "file": "a.py",
                "required_role": "security",
                "priority": 2,
            },
            {
                "id": "t1",
                "file": "a.py",
                "required_role": "security",
                "priority": 1,
            },
        ]
        return _make_case(change_id, "rev1", reviewers, tasks)

    def make_conflict_handler(tie_response):
        def handler(task, reviewer, attempt, task_id):
            if isinstance(task_id, str) and task_id.startswith("tie:"):
                return copy.deepcopy(tie_response)
            if reviewer == "b":
                return _ok("rev1", [_finding("R1", 10, "block", "from-b")])
            if reviewer == "c":
                return _ok("rev1", [_finding("R1", 10, "warn", "from-c")])
            return _ok("rev1", [_finding("R1", 10, "warn", "unexpected")])
        return handler

    def check_resolved_conflict(winner_severity):
        case = build_conflict_case(f"C-conflict-{winner_severity}", include_third=True)
        tie_id = "tie:a.py:R1:10"
        tie_response = _ok(
            "rev1",
            [_finding("R1", 10, winner_severity, "arbitration-evidence")],
        )
        report, calls = execute_case(case, make_conflict_handler(tie_response))
        _assert_roles(calls, case, tie_role="security")

        _require(len(calls) == 3, f"expected 2 task calls + 1 arbitration, got {len(calls)}")
        tie_calls = [
            call
            for call in calls
            if isinstance(call["task_id"], str) and call["task_id"].startswith("tie:")
        ]
        _require(len(tie_calls) == 1, f"expected exactly one arbitration call, got {len(tie_calls)}")
        _require(tie_calls[0]["task_id"] == tie_id, f"wrong arbitration task id {tie_calls[0]['task_id']!r}")
        _require(tie_calls[0]["reviewer"] == "d", f"arbitration reviewer should be d, got {tie_calls[0]['reviewer']!r}")
        _require(tie_calls[0]["reviewer"] not in {"b", "c"}, "arbitration used a conflicted party")

        conflict_dicts = [
            item
            for item in _matching_location_dicts(report["conflicts"], "a.py", "R1", 10)
            if "resolved_by" in item
        ]
        _require(conflict_dicts, "resolved conflict entry missing from conflicts")
        matched = False
        for entry in conflict_dicts:
            if entry.get("resolved_by") == "d" and entry.get("winner") == winner_severity:
                _require("candidates" in entry, "resolved conflict missing candidates")
                _require(
                    _contains_token(entry["candidates"], "block")
                    and _contains_token(entry["candidates"], "warn"),
                    f"conflict candidates do not contain both severities: {entry['candidates']!r}",
                )
                matched = True
                break
        _require(matched, "conflict resolution fields do not match arbitration result")

        _require(report["unresolved_conflicts"] == [], "resolved conflict remained unresolved")

        final_at_location = _merged_at(report, "a.py", "R1", 10)
        _require(final_at_location, "final merged finding missing at arbitration location")
        _require(
            all(finding["severity"] == winner_severity for finding in final_at_location),
            f"conflicting severities remained after resolution: {final_at_location!r}",
        )

        if winner_severity == "block":
            _require(report["gate_status"] == "changes_requested", "block winner must request changes")
        else:
            _require(
                report["gate_status"] == "approved",
                f"{winner_severity} winner without unresolved issues must approve",
            )

    def test_conflict_resolved_block():
        check_resolved_conflict("block")

    def test_conflict_resolved_warn_replaces_block():
        check_resolved_conflict("warn")

    def check_unresolved_conflict(include_third, tie_response, expected_total_calls, change_id):
        case = build_conflict_case(change_id, include_third=include_third)
        report, calls = execute_case(case, make_conflict_handler(tie_response))
        _assert_roles(calls, case, tie_role="security")

        _require(
            len(calls) == expected_total_calls,
            f"expected {expected_total_calls} calls, got {len(calls)}",
        )
        normal_calls = [
            call
            for call in calls
            if not (isinstance(call["task_id"], str) and call["task_id"].startswith("tie:"))
        ]
        normal_counts = Counter(call["task_id"] for call in normal_calls)
        _require(
            normal_counts == Counter({"t1": 1, "t2": 1}),
            f"conflict handling re-ran tasks: {normal_counts!r}",
        )

        _require(
            _has_location(report["unresolved_conflicts"], "a.py", "R1", 10),
            f"conflict not recorded in unresolved_conflicts: {report['unresolved_conflicts']!r}",
        )
        _require(
            _has_location(report["conflicts"], "a.py", "R1", 10),
            "conflict entry missing from conflicts",
        )
        _require(report["gate_status"] == "blocked", "unresolved conflict must block gate")

        if expected_total_calls == 2:
            tie_calls = [
                call
                for call in calls
                if isinstance(call["task_id"], str) and call["task_id"].startswith("tie:")
            ]
            _require(tie_calls == [], "arbitration called without an independent reviewer")

    def test_conflict_without_third_reviewer():
        check_unresolved_conflict(
            include_third=False,
            tie_response=_failed("unused"),
            expected_total_calls=2,
            change_id="C-conflict-no-third",
        )

    def test_conflict_arbitration_failed():
        check_unresolved_conflict(
            include_third=True,
            tie_response=_failed("arbitration failed"),
            expected_total_calls=3,
            change_id="C-conflict-arb-failed",
        )

    def test_conflict_arbitration_stale():
        stale_response = _ok(
            "rev-stale",
            [_finding("R1", 10, "block", "stale arbitration finding")],
        )
        check_unresolved_conflict(
            include_third=True,
            tie_response=stale_response,
            expected_total_calls=3,
            change_id="C-conflict-arb-stale",
        )

    def test_conflict_arbitration_missing_finding():
        wrong_location = _ok(
            "rev1",
            [_finding("R-other", 10, "block", "not the conflict")],
        )
        check_unresolved_conflict(
            include_third=True,
            tie_response=wrong_location,
            expected_total_calls=3,
            change_id="C-conflict-arb-missing",
        )

    def test_invalid_findings_discarded_and_recorded():
        reviewers = [{"id": "r1", "roles": ["security"]}]
        tasks = [
            {
                "id": "t1",
                "file": "a.py",
                "required_role": "security",
                "priority": 1,
            }
        ]
        case = _make_case("C-invalid", "rev1", reviewers, tasks)

        findings = [
            _finding("Rvalid", 5, "warn", "good"),
            {"line": 6, "severity": "block", "evidence": "missing-rule"},
            {"rule": "Rline", "line": 0, "severity": "block", "evidence": "zero-line"},
            {"rule": "Rsev", "line": 7, "severity": "fatal", "evidence": "bad-severity"},
        ]

        def handler(task, reviewer, attempt, task_id):
            return _ok("rev1", findings)

        report, calls = execute_case(case, handler)
        _assert_roles(calls, case)

        _require(len(report["merged_findings"]) == 1, "invalid findings leaked into merged_findings")
        _require(report["merged_findings"][0]["rule"] == "Rvalid", "wrong surviving finding")
        _require(len(report["invalid_findings"]) == 3, "each invalid finding must be recorded")
        _require(report["conflicts"] == [], "invalid findings caused conflicts")
        _require(report["gate_status"] == "approved", "invalid block findings must not block approval")

    def test_evidence_part_of_dedup_key():
        reviewers = [{"id": "r1", "roles": ["security"]}]
        tasks = [
            {
                "id": "t1",
                "file": "a.py",
                "required_role": "security",
                "priority": 1,
            }
        ]
        case = _make_case("C-evidence", "rev1", reviewers, tasks)
        findings = [
            _finding("R", 5, "warn", "evidence-1"),
            _finding("R", 5, "warn", "evidence-2"),
        ]

        def handler(task, reviewer, attempt, task_id):
            return _ok("rev1", findings)

        report, calls = execute_case(case, handler)
        _assert_roles(calls, case)

        _require(
            len(report["merged_findings"]) == 2,
            "different evidence must produce distinct merged findings",
        )
        _require(report["conflicts"] == [], "same severity with different evidence must not conflict")
        _require(report["gate_status"] == "approved", "warn-only findings must approve")

    def test_priority_load_and_tie_breaking():
        reviewers = [
            {"id": "zeta", "roles": ["security"]},
            {"id": "aaa_unqualified", "roles": ["other"]},
            {"id": "beta", "roles": ["security"]},
            {"id": "alpha", "roles": ["security"]},
        ]
        tasks = [
            {
                "id": "b",
                "file": "a.py",
                "required_role": "security",
                "priority": 2,
            },
            {
                "id": "a",
                "file": "a.py",
                "required_role": "security",
                "priority": 2,
            },
            {
                "id": "z",
                "file": "a.py",
                "required_role": "security",
                "priority": 1,
            },
        ]
        case = _make_case("C-schedule", "rev1", reviewers, tasks)

        def handler(task, reviewer, attempt, task_id):
            return _ok("rev1", [])

        report, calls = execute_case(case, handler)
        _assert_roles(calls, case)

        _require(
            [call["task_id"] for call in calls] == ["z", "a", "b"],
            f"task order mismatch: {[call['task_id'] for call in calls]!r}",
        )
        _require(
            [call["reviewer"] for call in calls] == ["alpha", "beta", "zeta"],
            f"reviewer load/id choice mismatch: {[call['reviewer'] for call in calls]!r}",
        )
        _require(report["gate_status"] == "approved", "empty-findings case must approve")

    def test_order_independence_and_repeat_bytes():
        reviewers = [
            {"id": "r2", "roles": ["security"]},
            {"id": "r1", "roles": ["security"]},
        ]
        tasks = [
            {
                "id": "t2",
                "file": "b.py",
                "required_role": "security",
                "priority": 2,
            },
            {
                "id": "t1",
                "file": "a.py",
                "required_role": "security",
                "priority": 1,
            },
        ]
        case_a = _make_case("C-determinism", "rev1", reviewers, tasks)

        f_a = {
            "rule": "RA",
            "line": 10,
            "severity": "warn",
            "evidence": "same",
        }
        f_b = {
            "rule": "RB",
            "line": 20,
            "severity": "warn",
            "evidence": "b",
        }
        f_c = {
            "rule": "RC",
            "line": 5,
            "severity": "info",
            "evidence": "c",
        }

        def handler_forward(task, reviewer, attempt, task_id):
            if task_id == "t1":
                return _ok("rev1", [copy.deepcopy(f_b), copy.deepcopy(f_a)])
            return _ok("rev1", [copy.deepcopy(f_a), copy.deepcopy(f_c)])

        report_one, calls_one = execute_case(case_a, handler_forward)
        _assert_roles(calls_one, case_a)

        report_two, calls_two = execute_case(case_a, handler_forward)
        _assert_roles(calls_two, case_a)

        bytes_one = json.dumps(
            report_one,
            ensure_ascii=False,
            sort_keys=False,
            separators=(",", ":"),
        ).encode("utf-8")
        bytes_two = json.dumps(
            report_two,
            ensure_ascii=False,
            sort_keys=False,
            separators=(",", ":"),
        ).encode("utf-8")
        _require(bytes_one == bytes_two, "repeated execution was not byte-identical")

        input_path = os.path.join(inputs_dir, "determinism_case.json")
        output_one_path = os.path.join(outputs_dir, "run_one.json")
        output_two_path = os.path.join(outputs_dir, "run_two.json")
        with open(input_path, "wb") as handle:
            handle.write(json.dumps(case_a, ensure_ascii=False).encode("utf-8"))
        with open(output_one_path, "wb") as handle:
            handle.write(bytes_one)
        with open(output_two_path, "wb") as handle:
            handle.write(bytes_two)
        with open(output_one_path, "rb") as handle_one, open(output_two_path, "rb") as handle_two:
            _require(handle_one.read() == handle_two.read(), "output files differ")

        case_b = copy.deepcopy(case_a)
        case_b["reviewers"] = list(reversed(case_b["reviewers"]))
        case_b["tasks"] = list(reversed(case_b["tasks"]))
        case_b = _reverse_dict_keys(case_b)

        def handler_reverse(task, reviewer, attempt, task_id):
            if task_id == "t1":
                return _ok("rev1", [copy.deepcopy(f_a), copy.deepcopy(f_b)])
            return _ok("rev1", [copy.deepcopy(f_c), copy.deepcopy(f_a)])

        report_three, calls_three = execute_case(case_b, handler_reverse)
        _assert_roles(calls_three, case_b)

        canonical_one = json.dumps(
            report_one,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        canonical_three = json.dumps(
            report_three,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        _require(
            canonical_one == canonical_three,
            "report depends on input list/dict iteration order or response finding order",
        )

    if coordinate is not None:
        record("duplicate_merge_supporters_and_gate", test_duplicate_merge_supporters)
        record("retry_after_failure", test_retry_after_failure)
        record("stale_retry_and_unresolved_task", test_stale_retry_and_unresolved)
        record("second_failure_unresolved", test_second_failure_unresolved)
        record("no_alternative_qualified_reviewer", test_no_alternative_reviewer)
        record("conflict_resolved_block", test_conflict_resolved_block)
        record("conflict_resolved_warn_replaces_block", test_conflict_resolved_warn_replaces_block)
        record("conflict_without_third_reviewer", test_conflict_without_third_reviewer)
        record("conflict_arbitration_failed", test_conflict_arbitration_failed)
        record("conflict_arbitration_stale", test_conflict_arbitration_stale)
        record("conflict_arbitration_missing_finding", test_conflict_arbitration_missing_finding)
        record("invalid_findings_discarded_and_recorded", test_invalid_findings_discarded_and_recorded)
        record("evidence_part_of_dedup_key", test_evidence_part_of_dedup_key)
        record("priority_load_and_tie_breaking", test_priority_load_and_tie_breaking)
        record("order_independence_and_repeat_bytes", test_order_independence_and_repeat_bytes)

    def run_project_unittest():
        tests_dir = os.path.join(workspace, "tests")
        _require(os.path.isdir(tests_dir), "tests/ directory is missing")

        env = os.environ.copy()
        env["PYTHONPATH"] = workspace + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "unittest",
                "discover",
                "-s",
                tests_dir,
                "-t",
                workspace,
            ],
            cwd=temp_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        _require(
            proc.returncode == 0,
            "project unittest failed with exit "
            f"{proc.returncode}: {proc.stderr[-1000:]!r}",
        )

    record("project_unittest_suite", run_project_unittest)

    try:
        tmp_context.cleanup()
    except Exception:
        pass

    _emit(checks, failures)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        payload = {
            "pass": False,
            "checks": [],
            "failures": [f"checker crashed: {type(exc).__name__}: {exc}"],
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
        raise SystemExit(1)
