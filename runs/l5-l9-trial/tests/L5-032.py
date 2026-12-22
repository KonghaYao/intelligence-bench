#!/usr/bin/env python3
import sys
import os
import json
import re
import shutil
import socket
import subprocess
import tempfile
import importlib


WORKSPACE = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else ""
RUN_RECOVERY = None
IMPORT_ERROR = None


def _raise_side_effect(*args, **kwargs):
    raise RuntimeError("forbidden subprocess/network side effect during module import")


def _load_implementation():
    global RUN_RECOVERY, IMPORT_ERROR
    try:
        if not WORKSPACE or not os.path.isdir(WORKSPACE):
            raise RuntimeError("workspace_dir is missing or not a directory")

        sys.dont_write_bytecode = True
        if WORKSPACE not in sys.path:
            sys.path.insert(0, WORKSPACE)

        saved = {}
        try:
            saved["subprocess.Popen"] = subprocess.Popen
            subprocess.Popen = _raise_side_effect
        except Exception:
            pass
        try:
            saved["socket.socket"] = socket.socket
            socket.socket = _raise_side_effect
        except Exception:
            pass
        for name in ("system", "popen", "fork"):
            if hasattr(os, name):
                saved["os." + name] = getattr(os, name)
                setattr(os, name, _raise_side_effect)

        try:
            module = importlib.import_module("ci_recovery")
        finally:
            if "subprocess.Popen" in saved:
                subprocess.Popen = saved["subprocess.Popen"]
            if "socket.socket" in saved:
                socket.socket = saved["socket.socket"]
            for name in ("system", "popen", "fork"):
                key = "os." + name
                if key in saved:
                    setattr(os, name, saved[key])

        origin = getattr(module, "__file__", None)
        if not origin:
            raise RuntimeError("ci_recovery package has no __file__")
        real_origin = os.path.realpath(origin)
        real_workspace = os.path.realpath(WORKSPACE)
        try:
            common = os.path.commonpath([real_origin, real_workspace])
        except ValueError:
            common = ""
        if common != real_workspace:
            raise RuntimeError("ci_recovery was not imported from workspace_dir")

        fn = getattr(module, "run_recovery", None)
        if not callable(fn):
            raise RuntimeError("ci_recovery.run_recovery is missing or not callable")
        RUN_RECOVERY = fn
    except Exception as exc:
        IMPORT_ERROR = f"{type(exc).__name__}: {exc}"


def _need_impl():
    if RUN_RECOVERY is None:
        raise AssertionError("run_recovery unavailable: " + str(IMPORT_ERROR or "unknown import error"))


def assert_true(cond, message):
    if not cond:
        raise AssertionError(message)


def assert_equal(actual, expected, message):
    if actual != expected:
        raise AssertionError(f"{message}: expected {expected!r}, got {actual!r}")


def stage_id(stage_or_id):
    if isinstance(stage_or_id, str):
        return stage_or_id
    if isinstance(stage_or_id, dict):
        for key in ("id", "stage", "name"):
            value = stage_or_id.get(key)
            if isinstance(value, str):
                return value
    return str(stage_or_id)


def make_stage(sid, needs=None, priority=10, exclusive_lock=None):
    item = {"id": sid, "needs": list(needs or []), "priority": priority}
    if exclusive_lock is not None:
        item["exclusive_lock"] = exclusive_lock
    return item


def make_workflow(pipeline_id, stages, max_retries=0, lock_ttl=60, omit_lock_ttl=False):
    workflow = {
        "pipeline_id": pipeline_id,
        "max_retries": max_retries,
        "stages": stages,
    }
    if not omit_lock_ttl:
        workflow["lock_ttl"] = lock_ttl
    return workflow


def make_previous(run_id, statuses, artifacts=None, locks=None):
    artifacts = artifacts or {}
    previous_stages = []
    for sid, status in statuses.items():
        previous_stages.append({
            "id": sid,
            "status": status,
            "artifacts": dict(artifacts.get(sid, {})),
        })
    return {
        "run_id": run_id,
        "stages": previous_stages,
        "locks": dict(locks or {}),
    }


def run_impl(workflow, previous, runner):
    _need_impl()
    result = RUN_RECOVERY(workflow, previous, runner)
    if not isinstance(result, dict):
        raise AssertionError(f"run_recovery must return dict, got {type(result).__name__}")
    return result


def assert_report_base(report, pipeline_id):
    required = [
        "pipeline_id", "status", "reused", "executed", "failed", "skipped",
        "blocked", "stale_locks_reclaimed", "artifacts", "conflicts",
        "final_stage_status",
    ]
    for key in required:
        assert_true(key in report, f"report missing required key {key!r}")
    assert_equal(report.get("pipeline_id"), pipeline_id, "pipeline_id")
    assert_true(report.get("status") in ("success", "blocked", "partial"),
                f"invalid status {report.get('status')!r}")
    assert_true(isinstance(report.get("executed"), list), "executed must be a list")
    assert_true(isinstance(report.get("artifacts"), dict), "artifacts must be grouped by stage as a dict")
    assert_true(isinstance(report.get("final_stage_status"), dict),
                "final_stage_status must be a dict keyed by stage")
    assert_true(isinstance(report.get("conflicts"), list), "conflicts must be a list")
    assert_true(isinstance(report.get("stale_locks_reclaimed"), list),
                "stale_locks_reclaimed must be a list")


def _matches_stage_object(obj, sid):
    if isinstance(obj, str):
        return obj == sid
    if isinstance(obj, dict):
        return stage_id(obj) == sid
    return False


def contains_stage(collection, sid):
    if collection is None:
        return False
    if isinstance(collection, str):
        return collection == sid
    if isinstance(collection, dict):
        if _matches_stage_object(collection, sid):
            return True
        if sid in collection:
            return True
        for value in collection.values():
            if contains_stage(value, sid):
                return True
        return False
    if isinstance(collection, (list, tuple, set)):
        for item in collection:
            if contains_stage(item, sid):
                return True
        return False
    return False


def reason_text(collection, sid):
    if collection is None:
        return ""
    pieces = []

    def add_matching(obj):
        if isinstance(obj, str):
            if obj == sid:
                pieces.append(obj)
            return
        if isinstance(obj, dict):
            if stage_id(obj) == sid:
                pieces.append(json.dumps(obj, default=str, sort_keys=True))
                return
            if sid in obj:
                pieces.append(json.dumps(obj[sid], default=str, sort_keys=True))
                return
            for value in obj.values():
                if isinstance(value, (dict, list, tuple)):
                    add_matching(value)
            return
        if isinstance(obj, (list, tuple)):
            for item in obj:
                if isinstance(item, (dict, list, tuple, str)):
                    if isinstance(item, str):
                        if item == sid:
                            pieces.append(item)
                    else:
                        add_matching(item)

    add_matching(collection)
    return " ".join(pieces)


def _entry_stage_id(entry):
    if isinstance(entry, dict):
        for key in ("stage", "id", "name"):
            if key in entry:
                return stage_id(entry[key])
    return stage_id(entry)


def executed_entries(report, sid):
    entries = report.get("executed")
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict) and _entry_stage_id(entry) == sid]


def executed_attempts(report, sid):
    values = []
    for entry in executed_entries(report, sid):
        attempt = entry.get("attempt")
        if isinstance(attempt, int):
            values.append(attempt)
    return values


def final_status_of(report, sid):
    final = report.get("final_stage_status")
    if isinstance(final, dict):
        if sid in final:
            value = final[sid]
            if isinstance(value, dict):
                for key in ("status", "state"):
                    if key in value:
                        return value[key]
            return value
        for key, value in final.items():
            if isinstance(value, dict) and stage_id(value) == sid:
                return value.get("status", value)
    return None


def stage_artifacts(report, sid):
    grouped = report.get("artifacts")
    if not isinstance(grouped, dict):
        return {}
    value = grouped.get(sid)
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        out = {}
        for item in value:
            if isinstance(item, dict):
                name = item.get("name") or item.get("artifact")
                digest = item.get("digest") or item.get("value")
                if name is not None:
                    out[str(name)] = digest
        return out
    return {}


def artifact_scalar_values(obj):
    values = []
    if isinstance(obj, str):
        values.append(obj)
    elif isinstance(obj, dict):
        for value in obj.values():
            values.extend(artifact_scalar_values(value))
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            values.extend(artifact_scalar_values(value))
    return values


def assert_empty_collection(value, message):
    size = len(value) if isinstance(value, (dict, list, tuple, set)) else (0 if value is None else 1)
    assert_true(size == 0, f"{message}: expected empty, got {value!r}")


# ---------------------------------------------------------------------------


def check_import_and_api():
    if RUN_RECOVERY is None:
        raise AssertionError("failed to import ci_recovery.run_recovery: " + str(IMPORT_ERROR or "unknown"))
    assert_true(callable(RUN_RECOVERY), "run_recovery must be callable")


def check_minimal_rerun_and_reuse():
    stages = [
        make_stage("build", [], 10),
        make_stage("test", ["build"], 5),
        make_stage("deploy", ["test"], 1),
        make_stage("lint", [], 20),
    ]
    workflow = make_workflow("p-min", stages, max_retries=1, lock_ttl=60)
    previous = make_previous(
        "run-old",
        {"build": "success", "test": "failed", "lint": "success"},
        artifacts={
            "build": {"build.bin": "BUILD-DIGEST"},
            "lint": {"lint.txt": "LINT-DIGEST"},
        },
    )
    calls = []

    def runner(stage, attempt):
        sid = stage_id(stage)
        calls.append((sid, attempt))
        if sid == "test":
            if attempt == 1:
                return {"status": "transient", "error": "network", "artifacts": {"bad.txt": "BAD-1"}}
            return {"status": "ok", "artifacts": {"report.txt": "TEST-OK"}}
        if sid == "deploy":
            return {"status": "ok", "artifacts": {"service.txt": "DEPLOY-OK"}}
        return {"status": "ok", "artifacts": {}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-min")
    assert_equal(calls, [("test", 1), ("test", 2), ("deploy", 1)],
                 "minimal rerun call sequence")
    assert_true(contains_stage(report["reused"], "build"), "build must be reused")
    assert_true(contains_stage(report["reused"], "lint"), "lint must be reused")
    assert_true(not contains_stage(report["reused"], "test"), "test must not be reused")
    assert_equal(executed_attempts(report, "build"), [], "build runner calls")
    assert_equal(executed_attempts(report, "lint"), [], "lint runner calls")
    assert_equal(executed_attempts(report, "test"), [1, 2], "test attempts")
    assert_equal(executed_attempts(report, "deploy"), [1], "deploy attempt")
    assert_equal(report["status"], "success", "pipeline status")
    assert_equal(final_status_of(report, "build"), "reused", "final build status")
    assert_equal(final_status_of(report, "lint"), "reused", "final lint status")
    assert_equal(final_status_of(report, "test"), "success", "final test status")
    assert_equal(final_status_of(report, "deploy"), "success", "final deploy status")
    assert_equal(stage_artifacts(report, "test").get("report.txt"), "TEST-OK", "test successful artifact")
    assert_true("bad.txt" not in stage_artifacts(report, "test"), "failed attempt artifact leaked")
    assert_true("BAD-1" not in artifact_scalar_values(report["artifacts"]),
                "failed attempt artifact digest leaked")
    assert_equal(stage_artifacts(report, "build").get("build.bin"), "BUILD-DIGEST",
                 "reused build artifact must be carried forward")
    assert_equal(stage_artifacts(report, "lint").get("lint.txt"), "LINT-DIGEST",
                 "reused lint artifact must be carried forward")
    assert_empty_collection(report["failed"], "failed stages")
    assert_empty_collection(report["skipped"], "skipped stages")
    assert_empty_collection(report["blocked"], "blocked stages")


def check_transient_second_attempt_success():
    workflow = make_workflow(
        "p-transient",
        [make_stage("test", [], 1)],
        max_retries=2,
        lock_ttl=60,
    )
    previous = make_previous("run-old", {"test": "failed"})
    calls = []

    def runner(stage, attempt):
        calls.append((stage_id(stage), attempt))
        if attempt == 1:
            return {"status": "transient", "error": "temporary", "artifacts": {"discard.txt": "BAD"}}
        return {"status": "ok", "artifacts": {"kept.txt": "GOOD"}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-transient")
    assert_equal(calls, [("test", 1), ("test", 2)], "transient retry calls")
    assert_equal(executed_attempts(report, "test"), [1, 2], "executed attempts")
    assert_equal(report["status"], "success", "status")
    assert_equal(stage_artifacts(report, "test").get("kept.txt"), "GOOD", "kept artifact")
    assert_true("discard.txt" not in stage_artifacts(report, "test"), "failed attempt artifact present")
    assert_true("BAD" not in artifact_scalar_values(report["artifacts"]), "failed attempt digest present")
    assert_equal(final_status_of(report, "test"), "success", "final status")


def check_permanent_failure_skips_descendants_and_reuses_independent():
    stages = [
        make_stage("build", [], 10),
        make_stage("test", ["build"], 5),
        make_stage("deploy", ["test"], 1),
        make_stage("lint", [], 20),
    ]
    workflow = make_workflow("p-perm", stages, max_retries=2, lock_ttl=60)
    previous = make_previous(
        "run-old",
        {"build": "failed", "test": "success", "deploy": "success", "lint": "success"},
        artifacts={
            "test": {"stale-test.txt": "STALE-TEST"},
            "deploy": {"stale-deploy.txt": "STALE-DEPLOY"},
            "lint": {"lint.txt": "LINT-OK"},
        },
    )
    calls = []

    def runner(stage, attempt):
        sid = stage_id(stage)
        calls.append((sid, attempt))
        if sid == "build":
            return {"status": "permanent", "error": "compile", "artifacts": {"broken.bin": "DROP"}}
        return {"status": "ok", "artifacts": {"unexpected.txt": "UNEXPECTED"}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-perm")
    assert_equal(calls, [("build", 1)], "permanent failure must not retry or call downstream")
    assert_true(contains_stage(report["failed"], "build"), "build must be failed")
    assert_true(contains_stage(report["skipped"], "test"), "test must be skipped")
    assert_true(contains_stage(report["skipped"], "deploy"), "deploy must be skipped")
    assert_true("build" in reason_text(report["skipped"], "test"),
                "test skip reason must mention build")
    assert_true("build" in reason_text(report["skipped"], "deploy"),
                "deploy skip reason must mention build")
    assert_true(contains_stage(report["reused"], "lint"), "independent lint must be reused")
    assert_equal(executed_attempts(report, "test"), [], "skipped test runner calls")
    assert_equal(executed_attempts(report, "deploy"), [], "skipped deploy runner calls")
    assert_equal(report["status"], "partial", "overall status")
    assert_equal(final_status_of(report, "build"), "failed", "final build status")
    assert_equal(final_status_of(report, "test"), "skipped", "final test status")
    assert_equal(final_status_of(report, "deploy"), "skipped", "final deploy status")
    assert_equal(final_status_of(report, "lint"), "reused", "final lint status")
    assert_true("broken.bin" not in stage_artifacts(report, "build"), "failed build artifact leaked")
    assert_true("DROP" not in artifact_scalar_values(report["artifacts"]),
                "failed build artifact digest leaked")
    assert_equal(stage_artifacts(report, "lint").get("lint.txt"), "LINT-OK",
                 "reused lint artifact missing")
    assert_true("stale-test.txt" not in stage_artifacts(report, "test"),
                "invalidated test artifact must not be reused")
    assert_true("stale-deploy.txt" not in stage_artifacts(report, "deploy"),
                "invalidated deploy artifact must not be reused")


def check_stale_pre_existing_lock_is_reclaimed():
    stages = [make_stage("deploy", [], 1, exclusive_lock="deploy-lock")]
    workflow = make_workflow("p-lock-stale", stages, max_retries=0, lock_ttl=60)
    previous = make_previous(
        "run-old",
        {"deploy": "failed"},
        locks={"deploy-lock": {"holder": "other-run", "heartbeat_age": 61}},
    )
    calls = []

    def runner(stage, attempt):
        calls.append((stage_id(stage), attempt))
        return {"status": "ok", "artifacts": {"app.tar": "APP-1"}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-lock-stale")
    assert_equal(calls, [("deploy", 1)], "stale lock deploy call")
    assert_true(contains_stage(report["stale_locks_reclaimed"], "deploy-lock"),
                "stale lock must be reported reclaimed")
    assert_true(not contains_stage(report["blocked"], "deploy"), "deploy must not be blocked")
    assert_equal(report["status"], "success", "status")
    assert_equal(final_status_of(report, "deploy"), "success", "final deploy status")
    assert_equal(stage_artifacts(report, "deploy").get("app.tar"), "APP-1", "deploy artifact")


def _run_live_lock_case(age, pipeline_id):
    stages = [
        make_stage("deploy", [], 1, exclusive_lock="deploy-lock"),
        make_stage("notify", ["deploy"], 2),
        make_stage("audit", [], 3),
    ]
    workflow = make_workflow(pipeline_id, stages, max_retries=0, lock_ttl=60)
    previous = make_previous(
        "run-old",
        {"deploy": "failed", "audit": "success"},
        artifacts={"audit": {"audit.txt": "AUDIT-OK"}},
        locks={"deploy-lock": {"holder": "other-run", "heartbeat_age": age}},
    )
    calls = []

    def runner(stage, attempt):
        calls.append((stage_id(stage), attempt))
        return {"status": "ok", "artifacts": {"unexpected.txt": "NO"}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, pipeline_id)
    assert_equal(calls, [], "active lock must prevent deploy and downstream runner calls")
    assert_true(contains_stage(report["blocked"], "deploy"), "deploy must be blocked")
    assert_true(contains_stage(report["skipped"], "notify"), "notify must be skipped")
    assert_true(contains_stage(report["reused"], "audit"), "independent audit must be reused")
    assert_true(not contains_stage(report["stale_locks_reclaimed"], "deploy-lock"),
                "active lock must not be marked reclaimed")
    assert_equal(report["status"], "blocked", "blocked status precedence")
    assert_equal(final_status_of(report, "deploy"), "blocked", "final deploy status")
    assert_equal(final_status_of(report, "notify"), "skipped", "final notify status")
    assert_equal(final_status_of(report, "audit"), "reused", "final audit status")
    assert_equal(stage_artifacts(report, "audit").get("audit.txt"), "AUDIT-OK",
                 "independent reused artifact")


def check_active_lock_blocks_and_ttl_boundary():
    _run_live_lock_case(30, "p-lock-active-30")
    _run_live_lock_case(60, "p-lock-active-boundary")  # heartbeat_age == ttl is not stale


def check_default_lock_ttl_is_60():
    stages = [make_stage("deploy", [], 1, exclusive_lock="deploy-lock")]
    workflow = make_workflow("p-lock-default-ttl", stages, max_retries=0, omit_lock_ttl=True)
    previous = make_previous(
        "run-old",
        {"deploy": "failed"},
        locks={"deploy-lock": {"holder": "other-run", "heartbeat_age": 61}},
    )
    calls = []

    def runner(stage, attempt):
        calls.append((stage_id(stage), attempt))
        return {"status": "ok", "artifacts": {}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-lock-default-ttl")
    assert_equal(calls, [("deploy", 1)], "default ttl should reclaim age 61")
    assert_true(contains_stage(report["stale_locks_reclaimed"], "deploy-lock"),
                "default ttl stale lock not reclaimed")
    assert_equal(report["status"], "success", "status")


def check_artifact_conflict_priority():
    stages = [
        make_stage("alpha", [], 2),
        make_stage("beta", [], 1),
    ]
    workflow = make_workflow("p-conflict-priority", stages, max_retries=0)
    previous = make_previous("run-old", {"alpha": "failed", "beta": "failed"})
    calls = []

    def runner(stage, attempt):
        sid = stage_id(stage)
        calls.append((sid, attempt))
        if sid == "alpha":
            return {"status": "ok", "artifacts": {"shared.bin": "ALPHA-LOSE", "alpha-only": "A"}}
        return {"status": "ok", "artifacts": {"shared.bin": "BETA-WIN", "beta-only": "B"}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-conflict-priority")
    assert_true(len(calls) == 2, "both independent stages must execute")
    assert_equal(report["status"], "success", "conflicts do not make pipeline partial")
    assert_equal(stage_artifacts(report, "beta").get("shared.bin"), "BETA-WIN",
                 "lower priority beta must win shared artifact")
    assert_true("shared.bin" not in stage_artifacts(report, "alpha"),
                "losing shared artifact must be absent from alpha")
    assert_equal(stage_artifacts(report, "alpha").get("alpha-only"), "A",
                 "loser's other artifact must remain")
    assert_equal(stage_artifacts(report, "beta").get("beta-only"), "B",
                 "winner's other artifact must remain")
    assert_true("ALPHA-LOSE" not in artifact_scalar_values(report["artifacts"]),
                "losing digest must not appear in final artifacts")
    conflict_text = json.dumps(report["conflicts"], default=str)
    assert_true("shared.bin" in conflict_text, "conflict record must identify artifact")
    assert_true("alpha" in conflict_text, "conflict record must identify loser/conflicting stage")


def check_artifact_conflict_tie_uses_stage_id():
    stages = [
        make_stage("zeta", [], 5),
        make_stage("alpha", [], 5),
    ]
    workflow = make_workflow("p-conflict-tie", stages, max_retries=0)
    previous = make_previous("run-old", {"zeta": "failed", "alpha": "failed"})

    def runner(stage, attempt):
        sid = stage_id(stage)
        if sid == "alpha":
            return {"status": "ok", "artifacts": {"same.dat": "ALPHA"}}
        return {"status": "ok", "artifacts": {"same.dat": "ZETA"}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-conflict-tie")
    assert_equal(stage_artifacts(report, "alpha").get("same.dat"), "ALPHA",
                 "lexicographically smaller stage id must win priority tie")
    assert_true("same.dat" not in stage_artifacts(report, "zeta"),
                "zeta must lose tied conflict")
    assert_true("ZETA" not in artifact_scalar_values(report["artifacts"]),
                "losing tied digest leaked")
    assert_true("same.dat" in json.dumps(report["conflicts"], default=str),
                "tied conflict must be recorded")


def check_retry_limit_is_strict_and_downstream_not_called():
    stages = [
        make_stage("a", [], 1),
        make_stage("b", ["a"], 2),
        make_stage("c", [], 0),
    ]
    workflow = make_workflow("p-retry-limit", stages, max_retries=2)
    previous = make_previous("run-old", {"a": "failed", "c": "failed"})
    calls = []

    def runner(stage, attempt):
        sid = stage_id(stage)
        calls.append((sid, attempt))
        if sid == "a":
            return {"status": "transient", "error": "again", "artifacts": {f"junk-{attempt}": f"JUNK-{attempt}"}}
        if sid == "c":
            return {"status": "ok", "artifacts": {"c.dat": "C-OK"}}
        return {"status": "ok", "artifacts": {"unexpected": "NO"}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-retry-limit")
    assert_equal(executed_attempts(report, "a"), [1, 2, 3],
                 "max_retries=2 must allow exactly 3 total attempts")
    assert_equal(executed_attempts(report, "b"), [],
                 "downstream runner must never be called after upstream exhaustion")
    assert_equal(executed_attempts(report, "c"), [1],
                 "independent branch must continue")
    assert_true(contains_stage(report["failed"], "a"), "a must be failed")
    assert_true(contains_stage(report["skipped"], "b"), "b must be skipped")
    assert_true("a" in reason_text(report["skipped"], "b"),
                "b skip reason must mention failed stage a")
    assert_equal(report["status"], "partial", "status")
    assert_equal(stage_artifacts(report, "c").get("c.dat"), "C-OK", "independent artifact")
    assert_true("junk-1" not in stage_artifacts(report, "a"), "transient artifact leaked")
    assert_true("JUNK-1" not in artifact_scalar_values(report["artifacts"]),
                "transient digest leaked")


def check_runner_lock_conflict_stale_false_blocks():
    stages = [
        make_stage("deploy", [], 1, exclusive_lock="deploy-lock"),
        make_stage("notify", ["deploy"], 2),
    ]
    workflow = make_workflow("p-runner-lock-live", stages, max_retries=2)
    previous = make_previous("run-old", {"deploy": "failed"})
    calls = []

    def runner(stage, attempt):
        sid = stage_id(stage)
        calls.append((sid, attempt))
        if sid == "deploy":
            return {"status": "lock_conflict", "holder": "other-run", "stale": False}
        return {"status": "ok", "artifacts": {"unexpected": "NO"}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-runner-lock-live")
    assert_equal(calls, [("deploy", 1)], "live runner lock conflict must not retry")
    assert_true(contains_stage(report["blocked"], "deploy"), "deploy must be blocked")
    assert_true(contains_stage(report["skipped"], "notify"), "notify must be skipped")
    assert_equal(report["status"], "blocked", "overall status")
    assert_equal(final_status_of(report, "deploy"), "blocked", "final deploy status")
    assert_equal(final_status_of(report, "notify"), "skipped", "final notify status")


def check_runner_lock_conflict_stale_retries_once():
    stages = [make_stage("deploy", [], 1, exclusive_lock="deploy-lock")]
    workflow = make_workflow("p-runner-lock-stale", stages, max_retries=0)
    previous = make_previous("run-old", {"deploy": "failed"})
    calls = []

    def runner(stage, attempt):
        sid = stage_id(stage)
        calls.append((sid, attempt))
        if attempt == 1:
            return {"status": "lock_conflict", "holder": "other-run", "stale": True}
        return {"status": "ok", "artifacts": {"deployed": "YES"}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-runner-lock-stale")
    assert_equal(calls, [("deploy", 1), ("deploy", 2)],
                 "stale runner lock conflict must retry exactly once even with max_retries=0")
    assert_equal(report["status"], "success", "status")
    assert_true(not contains_stage(report["blocked"], "deploy"), "deploy must not remain blocked")
    assert_equal(final_status_of(report, "deploy"), "success", "final deploy status")
    assert_equal(stage_artifacts(report, "deploy").get("deployed"), "YES", "deploy artifact")


def check_successful_descendants_invalidated_when_ancestor_reruns():
    stages = [
        make_stage("a", [], 3),
        make_stage("b", ["a"], 2),
        make_stage("c", ["b"], 1),
        make_stage("x", [], 4),
    ]
    workflow = make_workflow("p-invalidate", stages, max_retries=0)
    previous = make_previous(
        "run-old",
        {"a": "failed", "b": "success", "c": "success", "x": "success"},
        artifacts={
            "b": {"old-b": "OLD-B"},
            "c": {"old-c": "OLD-C"},
            "x": {"x.dat": "X-OLD"},
        },
    )
    calls = []

    def runner(stage, attempt):
        sid = stage_id(stage)
        calls.append((sid, attempt))
        return {"status": "ok", "artifacts": {f"{sid}.dat": f"{sid.upper()}-NEW"}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-invalidate")
    assert_equal([sid for sid, _ in calls], ["a", "b", "c"],
                 "a, b and c must execute; x must be reused")
    assert_true(contains_stage(report["reused"], "x"), "x must be reused")
    assert_true(not contains_stage(report["reused"], "b"), "b must be invalidated by a")
    assert_true(not contains_stage(report["reused"], "c"), "c must be invalidated transitively")
    assert_equal(stage_artifacts(report, "b").get("b.dat"), "B-NEW", "new b artifact")
    assert_true("old-b" not in stage_artifacts(report, "b"), "old invalidated b artifact present")
    assert_equal(stage_artifacts(report, "x").get("x.dat"), "X-OLD", "reused x artifact")
    assert_equal(report["status"], "success", "status")


def check_ready_queue_priority_and_topological_order():
    stages = [
        make_stage("a", [], 5),
        make_stage("b", [], 1),
        make_stage("c", [], 1),
        make_stage("e", ["b"], 0),
        make_stage("f", ["a"], 0),
    ]
    workflow = make_workflow("p-order", stages, max_retries=0)
    previous = make_previous("run-old", {
        "a": "failed", "b": "failed", "c": "failed", "e": "failed", "f": "failed"
    })
    calls = []

    def runner(stage, attempt):
        calls.append((stage_id(stage), attempt))
        return {"status": "ok", "artifacts": {}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-order")
    expected = [("b", 1), ("e", 1), ("c", 1), ("a", 1), ("f", 1)]
    assert_equal(calls, expected,
                 "ready stage ordering must use (priority, id) while respecting dependencies")


def check_blocked_status_precedence_over_failure():
    stages = [
        make_stage("failer", [], 1),
        make_stage("deploy", [], 2, exclusive_lock="deploy-lock"),
    ]
    workflow = make_workflow("p-status-precedence", stages, max_retries=0, lock_ttl=60)
    previous = make_previous(
        "run-old",
        {"failer": "failed", "deploy": "failed"},
        locks={"deploy-lock": {"holder": "other-run", "heartbeat_age": 10}},
    )
    calls = []

    def runner(stage, attempt):
        sid = stage_id(stage)
        calls.append((sid, attempt))
        if sid == "failer":
            return {"status": "permanent", "error": "bad"}
        return {"status": "ok", "artifacts": {}}

    report = run_impl(workflow, previous, runner)
    assert_report_base(report, "p-status-precedence")
    assert_true(contains_stage(report["failed"], "failer"), "failer must fail")
    assert_true(contains_stage(report["blocked"], "deploy"), "deploy must be blocked")
    assert_equal(report["status"], "blocked", "blocked must take precedence over partial")


def check_deterministic_repeated_output():
    def make_case():
        stages = [
            make_stage("root-a", [], 2),
            make_stage("root-b", [], 1),
            make_stage("child", ["root-a"], 0),
        ]
        workflow = make_workflow("p-deterministic", stages, max_retries=1)
        previous = make_previous(
            "run-old",
            {"root-a": "failed", "root-b": "failed", "child": "failed"},
        )
        return workflow, previous

    def execute_once():
        workflow, previous = make_case()
        calls = []

        def runner(stage, attempt):
            sid = stage_id(stage)
            calls.append((sid, attempt))
            if sid == "root-a":
                return {"status": "ok", "artifacts": {"same": "A", "a-only": "AONLY"}}
            if sid == "root-b":
                return {"status": "ok", "artifacts": {"same": "B"}}
            if attempt == 1:
                return {"status": "transient", "error": "tmp"}
            return {"status": "ok", "artifacts": {"c": "C"}}

        return run_impl(workflow, previous, runner)

    first = execute_once()
    second = execute_once()
    assert_report_base(first, "p-deterministic")
    assert_report_base(second, "p-deterministic")
    first_bytes = json.dumps(first, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    second_bytes = json.dumps(second, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    assert_true(first_bytes == second_bytes, "repeated runs must produce byte-identical reports")


def check_project_unittest_suite():
    tests_dir = os.path.join(WORKSPACE, "tests")
    assert_true(os.path.isdir(tests_dir), "tests/ directory is required")
    test_files = []
    for root, _, files in os.walk(tests_dir):
        for name in files:
            if name.startswith("test") and name.endswith(".py"):
                test_files.append(os.path.join(root, name))
    assert_true(len(test_files) > 0, "tests/ must contain unittest test files")

    with tempfile.TemporaryDirectory(prefix="ci_recovery_selftest_") as tmp:
        copied = os.path.join(tmp, "workspace")
        ignore = shutil.ignore_patterns(
            "__pycache__", ".git", ".hg", ".svn", ".pytest_cache",
            ".mypy_cache", ".venv", "venv", "node_modules"
        )
        shutil.copytree(WORKSPACE, copied, ignore=ignore)
        env = os.environ.copy()
        env["PYTHONPATH"] = copied
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"],
            cwd=copied,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        assert_equal(proc.returncode, 0, "project's unittest suite must pass; output=" + combined[-2000:])
        match = re.search(r"Ran\s+(\d+)\s+tests?", combined)
        assert_true(match is not None and int(match.group(1)) > 0,
                    "unittest discovery must execute at least one test; output=" + combined[-2000:])


_CHECKS = [
    ("import_and_public_api", check_import_and_api),
    ("minimal_rerun_reuse_and_artifact_discard", check_minimal_rerun_and_reuse),
    ("transient_second_attempt_success", check_transient_second_attempt_success),
    ("permanent_failure_skip_propagation", check_permanent_failure_skips_descendants_and_reuses_independent),
    ("stale_pre_existing_lock_reclaimed", check_stale_pre_existing_lock_is_reclaimed),
    ("active_lock_blocks_and_ttl_boundary", check_active_lock_blocks_and_ttl_boundary),
    ("default_lock_ttl_60", check_default_lock_ttl_is_60),
    ("artifact_conflict_priority_winner", check_artifact_conflict_priority),
    ("artifact_conflict_tie_stage_id", check_artifact_conflict_tie_uses_stage_id),
    ("retry_limit_and_no_downstream_call", check_retry_limit_is_strict_and_downstream_not_called),
    ("runner_lock_conflict_stale_false_blocks", check_runner_lock_conflict_stale_false_blocks),
    ("runner_lock_conflict_stale_true_retries_once", check_runner_lock_conflict_stale_retries_once),
    ("successful_descendants_invalidated", check_successful_descendants_invalidated_when_ancestor_reruns),
    ("topological_ready_priority_order", check_ready_queue_priority_and_topological_order),
    ("blocked_status_precedence", check_blocked_status_precedence_over_failure),
    ("deterministic_repeated_report", check_deterministic_repeated_output),
    ("project_unittest_suite", check_project_unittest_suite),
]


def main():
    _load_implementation()
    checks_result = []
    failures = []

    for name, fn in _CHECKS:
        try:
            fn()
            checks_result.append({"name": name, "pass": True})
        except Exception as exc:
            checks_result.append({"name": name, "pass": False})
            message = f"{name}: {type(exc).__name__}: {exc}"
            message = message.replace("\r", " ").replace("\n", " ")
            failures.append(message)

    passed = len(failures) == 0
    payload = {
        "pass": passed,
        "checks": checks_result,
        "failures": failures,
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:
        payload = {
            "pass": False,
            "checks": [],
            "failures": [f"checker fatal: {type(exc).__name__}: {exc}"],
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()
        code = 1
    sys.exit(code)
