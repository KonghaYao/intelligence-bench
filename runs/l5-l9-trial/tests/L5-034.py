#!/usr/bin/env python3
import json
import os
import re
import subprocess
import sys
import tempfile

HARNESS = r'''
import copy
import json
import sys
import traceback

RESULT_PATH = sys.argv[1]
results = []


def write_results():
    with open(RESULT_PATH, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False)


def require(cond, msg):
    if not cond:
        raise AssertionError(msg)


def eq(got, expected, msg):
    if got != expected:
        raise AssertionError(f"{msg}: expected {expected!r}, got {got!r}")


def run_test(name, fn):
    try:
        fn()
    except AssertionError as e:
        results.append({"name": name, "pass": False, "failures": [str(e)]})
    except Exception as e:
        results.append({
            "name": name,
            "pass": False,
            "failures": [f"{type(e).__name__}: {e}\n{traceback.format_exc()}"],
        })
    else:
        results.append({"name": name, "pass": True, "failures": []})


try:
    import doc_merge
    merge_edits = getattr(doc_merge, "merge_edits")
except Exception as e:
    results.append({
        "name": "api_import_callable",
        "pass": False,
        "failures": [f"cannot import doc_merge.merge_edits: {type(e).__name__}: {e}"],
    })
    write_results()
    sys.exit(0)

if not callable(merge_edits):
    results.append({
        "name": "api_import_callable",
        "pass": False,
        "failures": ["doc_merge.merge_edits exists but is not callable"],
    })
    write_results()
    sys.exit(0)

results.append({"name": "api_import_callable", "pass": True, "failures": []})

REPORT_KEYS = [
    "doc_id",
    "final_blocks",
    "applied",
    "auto_rebased",
    "duplicates_ignored",
    "rejected_conflicts",
    "resolved_conflicts",
    "unresolved_conflicts",
    "manual_resolution_tasks",
]
LIST_KEYS = REPORT_KEYS[1:]


def entry_edit_id(entry):
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        v = entry.get("edit_id")
        if v is None:
            v = entry.get("id")
        return v if isinstance(v, str) else None
    return None


def entries_for(entries, edit_id):
    return [e for e in entries if entry_edit_id(e) == edit_id]


def require_entry(entries, edit_id, msg):
    found = entries_for(entries, edit_id)
    require(len(found) >= 1, f"{msg}: no entry identifying edit {edit_id!r}")
    return found


def assert_report_shape(rep, doc_id):
    require(isinstance(rep, dict), "report must be a dict")
    for key in REPORT_KEYS:
        require(key in rep, f"report missing key {key!r}")
    eq(rep["doc_id"], doc_id, "report doc_id")
    for key in LIST_KEYS:
        require(isinstance(rep[key], list), f"report field {key!r} must be a list")

    block_ids = []
    for b in rep["final_blocks"]:
        require(isinstance(b, dict), "final_blocks entry must be a dict")
        for key in ("id", "version", "lines"):
            require(key in b, f"final_blocks entry missing {key!r}")
        require(isinstance(b["id"], str), "block id must be a string")
        require(isinstance(b["version"], int), "block version must be an int")
        require(
            isinstance(b["lines"], list) and all(isinstance(x, str) for x in b["lines"]),
            "block lines must be a list of strings",
        )
        block_ids.append(b["id"])

    eq(block_ids, sorted(block_ids), "final_blocks must be sorted by block id")
    eq(len(block_ids), len(set(block_ids)), "final_blocks must not contain duplicate block ids")

    for key in (
        "applied",
        "auto_rebased",
        "duplicates_ignored",
        "rejected_conflicts",
        "resolved_conflicts",
        "unresolved_conflicts",
    ):
        ids = [entry_edit_id(e) for e in rep[key]]
        if ids and all(v is not None for v in ids):
            eq(ids, sorted(ids), f"{key} must be sorted by edit_id")


def block_map(rep):
    return {b["id"]: b for b in rep["final_blocks"]}


def call_merge(doc, edits, resolver):
    before_doc = copy.deepcopy(doc)
    before_edits = copy.deepcopy(edits)
    rep = merge_edits(doc, edits, resolver)
    eq(doc, before_doc, "input document must not be mutated")
    eq(edits, before_edits, "input edits list must not be mutated")
    return rep


def resolved_entry(rep, edit_id):
    found = require_entry(rep["resolved_conflicts"], edit_id, "resolved_conflicts")
    eq(len(found), 1, f"expected one resolved entry for {edit_id}")
    item = found[0]
    require(isinstance(item, dict), "resolved_conflicts entry must be a dict")
    require("resolver_attempts" in item, "resolved entry missing resolver_attempts")
    require("decision" in item, "resolved entry missing decision")
    return item


def applied_entry(rep, edit_id):
    found = require_entry(rep["applied"], edit_id, "applied")
    eq(len(found), 1, f"expected one applied entry for {edit_id}")
    item = found[0]
    require(isinstance(item, dict), "applied entry must be a dict")
    for key in ("edit_id", "block_id", "from_version", "to_version"):
        require(key in item, f"applied entry missing {key!r}")
    return item


def validate_conflict(conflict, expected_block, expected_edit, expected_current,
                      expected_candidate=None):
    require(isinstance(conflict, dict), "conflict passed to resolver must be a dict")
    for key in ("block_id", "edit_id", "current_lines", "candidate_lines"):
        require(key in conflict, f"conflict missing {key!r}")
    eq(conflict["block_id"], expected_block, "conflict block_id")
    eq(conflict["edit_id"], expected_edit, "conflict edit_id")
    eq(conflict["current_lines"], expected_current, "conflict current_lines")
    require(
        isinstance(conflict["candidate_lines"], list)
        and all(isinstance(x, str) for x in conflict["candidate_lines"]),
        "conflict candidate_lines must be a list of strings",
    )
    if expected_candidate is not None:
        eq(conflict["candidate_lines"], expected_candidate, "conflict candidate_lines")


def test_basic_apply():
    doc = {
        "doc_id": "doc-basic",
        "blocks": [
            {"id": "b2", "version": 1, "lines": ["x", "y"]},
            {"id": "b1", "version": 2, "lines": ["a", "b", "c", "d"]},
        ],
    }
    edits = [
        {
            "edit_id": "e2", "editor": "ed", "block_id": "b2",
            "base_version": 1, "start": 1, "end": 2, "lines": ["Y"],
        },
        {
            "edit_id": "e1", "editor": "ed", "block_id": "b1",
            "base_version": 2, "start": 1, "end": 2, "lines": ["B1", "B2"],
        },
    ]
    calls = [0]

    def resolver(conflict):
        calls[0] += 1
        return {"decision": "accept_current"}

    rep = call_merge(doc, edits, resolver)
    assert_report_shape(rep, "doc-basic")
    eq(calls[0], 0, "resolver calls for non-conflicting edits")

    bm = block_map(rep)
    eq([b["id"] for b in rep["final_blocks"]], ["b1", "b2"], "final_blocks order")
    eq(bm["b1"]["version"], 3, "b1 version")
    eq(bm["b1"]["lines"], ["a", "B1", "B2", "c", "d"], "b1 lines")
    eq(bm["b2"]["version"], 2, "b2 version")
    eq(bm["b2"]["lines"], ["x", "Y"], "b2 lines")

    eq([entry_edit_id(e) for e in rep["applied"]], ["e1", "e2"], "applied ordering")
    a1 = applied_entry(rep, "e1")
    eq(a1["block_id"], "b1", "e1 block_id")
    eq(a1["from_version"], 2, "e1 from_version")
    eq(a1["to_version"], 3, "e1 to_version")
    a2 = applied_entry(rep, "e2")
    eq(a2["block_id"], "b2", "e2 block_id")
    eq(a2["from_version"], 1, "e2 from_version")
    eq(a2["to_version"], 2, "e2 to_version")

    for key in (
        "auto_rebased", "duplicates_ignored", "rejected_conflicts",
        "resolved_conflicts", "unresolved_conflicts", "manual_resolution_tasks",
    ):
        eq(rep[key], [], f"{key} should be empty")

    doc2 = copy.deepcopy(doc)
    edits2 = copy.deepcopy(edits)
    calls2 = [0]

    def resolver2(conflict):
        calls2[0] += 1
        return {"decision": "accept_current"}

    rep2 = merge_edits(doc2, edits2, resolver2)
    eq(rep2, rep, "repeated call must return equal report")
    j1 = json.dumps(rep, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    j2 = json.dumps(rep2, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    eq(j1, j2, "repeated call canonical bytes")
    eq(calls2[0], 0, "resolver calls on repeated non-conflicting call")


def test_auto_rebase_boundary():
    doc = {
        "doc_id": "doc-auto", 
        "blocks": [
            {"id": "b", "version": 1, "lines": ["L0", "L1", "L2", "L3", "L4"]},
        ],
    }
    edits = [
        {
            "edit_id": "a", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 1, "end": 2, "lines": ["A1", "A2"],
        },
        {
            "edit_id": "b", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 2, "end": 3, "lines": ["B2", "B2b"],
        },
    ]
    calls = [0]

    def resolver(conflict):
        calls[0] += 1
        return {"decision": "accept_current"}

    rep = call_merge(doc, edits, resolver)
    assert_report_shape(rep, "doc-auto")
    eq(calls[0], 0, "resolver calls for disjoint adjacent edits")
    b = block_map(rep)["b"]
    eq(b["version"], 3, "auto-rebased block version")
    eq(
        b["lines"],
        ["L0", "A1", "A2", "B2", "B2b", "L3", "L4"],
        "auto-rebased line position/content",
    )
    eq(len(rep["auto_rebased"]), 1, "auto_rebased length")
    require_entry(rep["auto_rebased"], "b", "auto_rebased")
    require_entry(rep["applied"], "a", "applied a")
    ab = applied_entry(rep, "b")
    eq(ab["to_version"], 3, "auto-rebased applied to_version")
    eq(rep["resolved_conflicts"], [], "no resolved conflicts")
    eq(rep["unresolved_conflicts"], [], "no unresolved conflicts")


def test_auto_rebase_multiple_shifts():
    doc = {
        "doc_id": "doc-multi-shift",
        "blocks": [
            {"id": "b", "version": 1, "lines": ["0", "1", "2", "3", "4", "5", "6"]},
        ],
    }
    edits = [
        {
            "edit_id": "a", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 1, "end": 2, "lines": ["A1", "A2"],
        },
        {
            "edit_id": "b", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 3, "end": 4, "lines": [],
        },
        {
            "edit_id": "c", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 5, "end": 6, "lines": ["C5", "C5b"],
        },
    ]
    calls = [0]

    def resolver(conflict):
        calls[0] += 1
        return {"decision": "accept_current"}

    rep = call_merge(doc, edits, resolver)
    assert_report_shape(rep, "doc-multi-shift")
    eq(calls[0], 0, "resolver calls for multiple auto-rebases")
    b = block_map(rep)["b"]
    eq(b["version"], 4, "final version after three accepted edits")
    eq(
        b["lines"],
        ["0", "A1", "A2", "2", "4", "C5", "C5b", "6"],
        "line positions after positive and negative shifts",
    )
    eq([entry_edit_id(e) for e in rep["auto_rebased"]], ["b", "c"], "auto_rebased entries")
    eq(rep["resolved_conflicts"], [], "no resolved conflicts")
    eq(rep["unresolved_conflicts"], [], "no unresolved conflicts")


def make_conflict_case(decision, merge_lines=None):
    doc = {
        "doc_id": f"doc-conflict-{decision}",
        "blocks": [
            {"id": "b", "version": 1, "lines": ["a", "b", "c", "d"]},
        ],
    }
    edits = [
        {
            "edit_id": "e1", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 1, "end": 3, "lines": ["X"],
        },
        {
            "edit_id": "e2", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 2, "end": 3, "lines": ["Y"],
        },
    ]
    captured = []

    def resolver(conflict):
        captured.append(copy.deepcopy(conflict))
        if decision == "merge":
            return {"decision": "merge", "lines": list(merge_lines)}
        return {"decision": decision}

    rep = call_merge(doc, edits, resolver)
    assert_report_shape(rep, f"doc-conflict-{decision}")
    eq(len(captured), 1, f"resolver call count for {decision}")
    validate_conflict(
        captured[0],
        "b",
        "e2",
        ["a", "X", "d"],
        ["a", "b", "Y", "d"],
    )
    item = resolved_entry(rep, "e2")
    eq(item["resolver_attempts"], 1, "resolver_attempts")
    eq(item["decision"], decision, "resolved decision")
    eq(rep["unresolved_conflicts"], [], "no unresolved conflicts")
    eq(rep["manual_resolution_tasks"], [], "no manual tasks")
    b = block_map(rep)["b"]
    eq(b["version"], 3, "version increments after accepted conflict resolution")
    return rep, b


def test_accept_current():
    _, b = make_conflict_case("accept_current")
    eq(b["lines"], ["a", "X", "d"], "accept_current final lines")


def test_accept_candidate():
    _, b = make_conflict_case("accept_candidate")
    eq(b["lines"], ["a", "b", "Y", "d"], "accept_candidate final lines")


def test_merge_decision():
    _, b = make_conflict_case("merge", ["a", "M", "d"])
    eq(b["lines"], ["a", "M", "d"], "merge final lines")


def test_failed_then_success():
    doc = {
        "doc_id": "doc-retry-failed",
        "blocks": [{"id": "b", "version": 1, "lines": ["a", "b", "c", "d"]}],
    }
    edits = [
        {
            "edit_id": "e1", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 1, "end": 3, "lines": ["X"],
        },
        {
            "edit_id": "e2", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 2, "end": 3, "lines": ["Y"],
        },
    ]
    calls = [0]
    captured = []

    def resolver(conflict):
        captured.append(copy.deepcopy(conflict))
        n = calls[0]
        calls[0] += 1
        if n == 0:
            return {"status": "failed", "error": "temporary"}
        return {"decision": "accept_candidate"}

    rep = call_merge(doc, edits, resolver)
    assert_report_shape(rep, "doc-retry-failed")
    eq(calls[0], 2, "failed response then success must make exactly two resolver calls")
    eq(len(captured), 2, "captured conflict count")
    for c in captured:
        validate_conflict(c, "b", "e2", ["a", "X", "d"], ["a", "b", "Y", "d"])
    item = resolved_entry(rep, "e2")
    eq(item["resolver_attempts"], 2, "resolver_attempts after retry")
    eq(item["decision"], "accept_candidate", "final decision after retry")
    eq(block_map(rep)["b"]["lines"], ["a", "b", "Y", "d"], "final lines after retry")
    eq(block_map(rep)["b"]["version"], 3, "final version after retry")
    eq(rep["unresolved_conflicts"], [], "no unresolved conflicts after retry success")


def test_exception_then_success():
    doc = {
        "doc_id": "doc-retry-exception",
        "blocks": [{"id": "b", "version": 1, "lines": ["a", "b", "c", "d"]}],
    }
    edits = [
        {
            "edit_id": "e1", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 1, "end": 3, "lines": ["X"],
        },
        {
            "edit_id": "e2", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 2, "end": 3, "lines": ["Y"],
        },
    ]
    calls = [0]

    def resolver(conflict):
        n = calls[0]
        calls[0] += 1
        if n == 0:
            raise RuntimeError("temporary resolver failure")
        return {"decision": "merge", "lines": ["a", "M", "d"]}

    rep = call_merge(doc, edits, resolver)
    assert_report_shape(rep, "doc-retry-exception")
    eq(calls[0], 2, "exception then success must make exactly two resolver calls")
    item = resolved_entry(rep, "e2")
    eq(item["resolver_attempts"], 2, "resolver_attempts after exception retry")
    eq(item["decision"], "merge", "final merge decision")
    eq(block_map(rep)["b"]["lines"], ["a", "M", "d"], "merged lines")
    eq(block_map(rep)["b"]["version"], 3, "version after exception retry")


def test_continuous_failure_then_later_edit():
    doc = {
        "doc_id": "doc-unresolved",
        "blocks": [{"id": "b", "version": 1, "lines": ["a", "b", "c", "d"]}],
    }
    edits = [
        {
            "edit_id": "e1", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 1, "end": 3, "lines": ["X"],
        },
        {
            "edit_id": "e2", "editor": "ed", "block_id": "b",
            "base_version": 1, "start": 2, "end": 3, "lines": ["Y"],
        },
        {
            "edit_id": "e3", "editor": "ed", "block_id": "b",
            "base_version": 2, "start": 0, "end": 1, "lines": ["A0"],
        },
    ]
    calls = [0]

    def resolver(conflict):
        n = calls[0]
        calls[0] += 1
        if n == 0:
            raise RuntimeError("first failure")
        return {"status": "failed", "error": "second failure"}

    rep = call_merge(doc, edits, resolver)
    assert_report_shape(rep, "doc-unresolved")
    eq(calls[0], 2, "continuous failure must stop after two resolver calls")
    b = block_map(rep)["b"]
    eq(b["version"], 3, "later direct edit must apply after unresolved conflict")
    eq(b["lines"], ["A0", "X", "d"], "final lines after unresolved conflict and later edit")

    eq(len(rep["unresolved_conflicts"]), 1, "unresolved_conflicts length")
    require_entry(rep["unresolved_conflicts"], "e2", "unresolved_conflicts")
    eq(len(rep["manual_resolution_tasks"]), 1, "manual_resolution_tasks length")
    require_entry(rep["manual_resolution_tasks"], "e2", "manual_resolution_tasks")
    manual = entries_for(rep["manual_resolution_tasks"], "e2")[0]
    if isinstance(manual, dict) and "block_id" in manual:
        eq(manual["block_id"], "b", "manual task block_id")

    eq(rep["resolved_conflicts"], [], "failed conflict must not be resolved")
    eq(entries_for(rep["applied"], "e2"), [], "unresolved edit must not be applied")
    require_entry(rep["applied"], "e1", "applied e1")
    require_entry(rep["applied"], "e3", "applied later edit e3")


def test_duplicate_and_rejected():
    doc = {
        "doc_id": "doc-dup",
        "blocks": [{"id": "b", "version": 1, "lines": ["a", "b", "c"]}],
    }
    original_edit = {
        "edit_id": "e1", "editor": "ed", "block_id": "b",
        "base_version": 1, "start": 1, "end": 2, "lines": ["X"],
    }
    exact_duplicate = copy.deepcopy(original_edit)
    mismatched = {
        "edit_id": "e1", "editor": "ed", "block_id": "b",
        "base_version": 1, "start": 1, "end": 2, "lines": ["Y"],
    }
    edits = [copy.deepcopy(original_edit), exact_duplicate, mismatched]
    calls = [0]

    def resolver(conflict):
        calls[0] += 1
        return {"decision": "accept_current"}

    rep = call_merge(doc, edits, resolver)
    assert_report_shape(rep, "doc-dup")
    eq(calls[0], 0, "duplicate handling must not invoke resolver")
    b = block_map(rep)["b"]
    eq(b["version"], 2, "duplicate/rejected edit must not change version twice")
    eq(b["lines"], ["a", "X", "c"], "first result must be preserved")
    eq(len(rep["applied"]), 1, "only first delivery applied")
    require_entry(rep["applied"], "e1", "applied first e1")
    eq(len(rep["duplicates_ignored"]), 1, "duplicates_ignored length")
    require_entry(rep["duplicates_ignored"], "e1", "duplicates_ignored")
    eq(len(rep["rejected_conflicts"]), 1, "rejected_conflicts length")
    require_entry(rep["rejected_conflicts"], "e1", "rejected_conflicts")
    eq(rep["resolved_conflicts"], [], "no resolved conflicts for duplicates")
    eq(rep["unresolved_conflicts"], [], "no unresolved conflicts for duplicates")
    eq(rep["manual_resolution_tasks"], [], "no manual tasks for duplicates")


def test_nonexistent_base_conflict():
    doc = {
        "doc_id": "doc-missing-base",
        "blocks": [{"id": "b", "version": 1, "lines": ["a", "b", "c"]}],
    }
    edits = [
        {
            "edit_id": "e1", "editor": "ed", "block_id": "b",
            "base_version": 0, "start": 0, "end": 1, "lines": ["Z"],
        },
    ]
    captured = []

    def resolver(conflict):
        captured.append(copy.deepcopy(conflict))
        return {"decision": "accept_current"}

    rep = call_merge(doc, edits, resolver)
    assert_report_shape(rep, "doc-missing-base")
    eq(len(captured), 1, "missing base_version must produce one conflict")
    validate_conflict(captured[0], "b", "e1", ["a", "b", "c"], None)
    item = resolved_entry(rep, "e1")
    eq(item["resolver_attempts"], 1, "missing-base resolver attempts")
    eq(item["decision"], "accept_current", "missing-base decision")
    b = block_map(rep)["b"]
    eq(b["lines"], ["a", "b", "c"], "accept_current preserves content")
    eq(b["version"], 2, "accepted conflict resolution increments version")
    eq(rep["unresolved_conflicts"], [], "missing-base conflict resolved")
    eq(rep["manual_resolution_tasks"], [], "no manual tasks for resolved missing base")


run_test("api_basic_apply_immutability_determinism", test_basic_apply)
run_test("api_auto_rebase_boundary", test_auto_rebase_boundary)
run_test("api_auto_rebase_multiple_shifts", test_auto_rebase_multiple_shifts)
run_test("api_conflict_accept_current", test_accept_current)
run_test("api_conflict_accept_candidate", test_accept_candidate)
run_test("api_conflict_merge", test_merge_decision)
run_test("api_resolver_failed_then_success", test_failed_then_success)
run_test("api_resolver_exception_then_success", test_exception_then_success)
run_test("api_resolver_continuous_failure_then_later_edit",
         test_continuous_failure_then_later_edit)
run_test("api_idempotent_duplicate_and_mismatch_rejection", test_duplicate_and_rejected)
run_test("api_nonexistent_base_conflict", test_nonexistent_base_conflict)

write_results()
sys.exit(0)
'''


def _print_result(checks, failures):
    payload = {
        "pass": len(failures) == 0,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0 if payload["pass"] else 1


def main():
    checks = []
    failures = []

    def add_check(name, passed, failure=None):
        checks.append({"name": name, "pass": bool(passed)})
        if not passed:
            failures.append(f"{name}: {failure if failure else 'failed'}")

    if len(sys.argv) != 2:
        add_check("cli_arguments", False, "usage: python3 check.py <workspace_dir>")
        return _print_result(checks, failures)

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        add_check("workspace_directory", False, f"not a directory: {workspace}")
        return _print_result(checks, failures)

    add_check("workspace_directory", True)

    with tempfile.TemporaryDirectory(prefix="doc_merge_check_") as tmpdir:
        harness_path = os.path.join(tmpdir, "harness.py")
        result_path = os.path.join(tmpdir, "results.json")
        pycache_prefix = os.path.join(tmpdir, "pycache")

        with open(harness_path, "w", encoding="utf-8") as f:
            f.write(HARNESS)

        env = os.environ.copy()
        env["PYTHONPATH"] = workspace
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPYCACHEPREFIX"] = pycache_prefix

        try:
            proc = subprocess.run(
                [sys.executable, "-B", harness_path, result_path],
                cwd=workspace,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=90,
            )
            harness_returncode = proc.returncode
            harness_stderr = proc.stderr
        except subprocess.TimeoutExpired:
            harness_returncode = None
            harness_stderr = "API harness timed out"
        except Exception as e:
            harness_returncode = None
            harness_stderr = f"API harness execution error: {type(e).__name__}: {e}"

        if os.path.isfile(result_path):
            try:
                with open(result_path, "r", encoding="utf-8") as f:
                    api_results = json.load(f)
                if not isinstance(api_results, list):
                    raise ValueError("results.json is not a list")
            except Exception as e:
                api_results = []
                add_check("api_harness_result_parse", False,
                          f"{type(e).__name__}: {e}")
            else:
                for item in api_results:
                    if not isinstance(item, dict) or "name" not in item or "pass" not in item:
                        add_check("api_harness_result_entry", False,
                                  f"malformed result entry: {item!r}")
                        continue
                    failure = None
                    if not item.get("pass"):
                        raw_failures = item.get("failures") or item.get("failure") or []
                        if isinstance(raw_failures, list):
                            failure = "; ".join(str(x) for x in raw_failures)
                        else:
                            failure = str(raw_failures)
                    add_check(str(item["name"]), bool(item.get("pass")), failure)
        else:
            add_check("api_harness_result", False,
                      f"harness did not produce results; returncode={harness_returncode!r}, "
                      f"stderr={harness_stderr[-2000:]!r}")

        if harness_returncode != 0:
            add_check("api_harness_process", False,
                      f"returncode={harness_returncode!r}, stderr={harness_stderr[-2000:]!r}")

        # Verify that the project includes a tests/ directory and runnable unittest tests.
        tests_dir = os.path.join(workspace, "tests")
        test_py_files = []
        if os.path.isdir(tests_dir):
            for root, _, files in os.walk(tests_dir):
                for name in files:
                    if name.endswith(".py"):
                        test_py_files.append(os.path.join(root, name))

        add_check(
            "project_tests_directory",
            os.path.isdir(tests_dir) and len(test_py_files) > 0,
            "workspace/tests directory with Python unittest files is required",
        )

        if os.path.isdir(tests_dir):
            try:
                test_proc = subprocess.run(
                    [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
                    cwd=workspace,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=120,
                )
                combined = (test_proc.stdout or "") + "\n" + (test_proc.stderr or "")
                match = re.search(r"Ran\s+(\d+)\s+test", combined)
                test_count = int(match.group(1)) if match else 0
                passed = test_proc.returncode == 0 and test_count > 0
                detail = None
                if not passed:
                    detail = (
                        f"returncode={test_proc.returncode}, tests_run={test_count}, "
                        f"output={combined[-2000:]!r}"
                    )
                add_check("project_unittest_suite", passed, detail)
            except subprocess.TimeoutExpired:
                add_check("project_unittest_suite", False, "unittest discovery timed out")
            except Exception as e:
                add_check("project_unittest_suite", False,
                          f"{type(e).__name__}: {e}")
        else:
            add_check("project_unittest_suite", False, "tests directory does not exist")

    return _print_result(checks, failures)


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as e:
        checks = [{"name": "checker_internal", "pass": False}]
        failures = [f"checker internal error: {type(e).__name__}: {e}"]
        exit_code = _print_result(checks, failures)
    sys.exit(exit_code)
