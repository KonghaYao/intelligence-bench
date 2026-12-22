import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


TIMEOUT_SECONDS = 30


class CheckError(AssertionError):
    pass


def require(condition, message):
    if not condition:
        raise CheckError(message)


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def decode(data):
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def write_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def invoke_paths(workspace, scenario_path, out_path):
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(workspace) + (os.pathsep + existing if existing else "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    cmd = [
        sys.executable,
        "-B",
        "-m",
        "lock_coordinator",
        "run",
        "--scenario",
        str(scenario_path),
        "--out",
        str(out_path),
    ]

    return subprocess.run(
        cmd,
        cwd=str(workspace),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=TIMEOUT_SECONDS,
    )


def invoke_scenario(workspace, tmpdir, scenario, tag):
    scenario_path = tmpdir / (tag + "_scenario.json")
    out_path = tmpdir / (tag + "_report.json")
    write_json(scenario_path, scenario)
    proc = invoke_paths(workspace, scenario_path, out_path)
    return proc, out_path


def validate_report(report):
    require(isinstance(report, dict), "report must be a JSON object")

    required_top = {"status", "rounds", "tasks", "deadlocks", "metrics"}
    missing = required_top - set(report.keys())
    require(not missing, "report missing top-level fields: %s" % sorted(missing))

    require(
        report["status"] in {"completed", "failed", "partial", "timeout"},
        "invalid report status: %r" % (report["status"],),
    )
    require(is_int(report["rounds"]) and report["rounds"] >= 0, "rounds must be a non-negative integer")
    require(isinstance(report["tasks"], list), "tasks must be a list")
    require(isinstance(report["deadlocks"], list), "deadlocks must be a list")
    require(isinstance(report["metrics"], dict), "metrics must be an object")

    task_fields = {
        "task_id",
        "status",
        "attempts",
        "retries",
        "completed_round",
        "failed_reason",
    }
    seen_task_ids = set()
    task_status_counts = {"completed": 0, "failed": 0, "pending": 0}

    for index, task in enumerate(report["tasks"]):
        require(isinstance(task, dict), "task[%d] must be an object" % index)
        missing_fields = task_fields - set(task.keys())
        require(not missing_fields, "task[%d] missing fields: %s" % (index, sorted(missing_fields)))

        task_id = task["task_id"]
        require(isinstance(task_id, str) and task_id != "", "task[%d] has invalid task_id" % index)
        require(task_id not in seen_task_ids, "duplicate task_id in report: %s" % task_id)
        seen_task_ids.add(task_id)

        status = task["status"]
        require(status in task_status_counts, "task %s has invalid status %r" % (task_id, status))
        task_status_counts[status] += 1

        require(is_int(task["attempts"]) and task["attempts"] >= 0, "task %s has invalid attempts" % task_id)
        require(is_int(task["retries"]) and task["retries"] >= 0, "task %s has invalid retries" % task_id)

        completed_round = task["completed_round"]
        require(
            completed_round is None or (is_int(completed_round) and completed_round >= 1),
            "task %s has invalid completed_round" % task_id,
        )
        if completed_round is not None:
            require(
                completed_round <= report["rounds"],
                "task %s completed_round exceeds report rounds" % task_id,
            )

        failed_reason = task["failed_reason"]
        require(
            failed_reason is None or isinstance(failed_reason, str),
            "task %s has invalid failed_reason" % task_id,
        )

        if status == "completed":
            require(completed_round is not None, "completed task %s lacks completed_round" % task_id)
        if status == "failed":
            require(
                isinstance(failed_reason, str) and failed_reason != "",
                "failed task %s lacks failed_reason" % task_id,
            )

    deadlock_fields = {"round", "cycle", "victim", "action"}
    failed_action_count = 0

    for index, event in enumerate(report["deadlocks"]):
        require(isinstance(event, dict), "deadlock[%d] must be an object" % index)
        missing_fields = deadlock_fields - set(event.keys())
        require(
            not missing_fields,
            "deadlock[%d] missing fields: %s" % (index, sorted(missing_fields)),
        )

        require(
            is_int(event["round"]) and 1 <= event["round"] <= report["rounds"],
            "deadlock[%d] has invalid round" % index,
        )
        cycle = event["cycle"]
        require(isinstance(cycle, list) and len(cycle) >= 2, "deadlock[%d] has invalid cycle" % index)
        require(all(isinstance(x, str) and x != "" for x in cycle), "deadlock[%d] cycle has invalid ids" % index)
        require(len(cycle) == len(set(cycle)), "deadlock[%d] cycle contains duplicate ids" % index)
        require(
            all(x in seen_task_ids for x in cycle),
            "deadlock[%d] cycle contains unknown task id" % index,
        )
        require(event["victim"] in cycle, "deadlock[%d] victim is not in cycle" % index)
        require(event["action"] in {"retry", "failed"}, "deadlock[%d] has invalid action" % index)
        if event["action"] == "failed":
            failed_action_count += 1

    metric_fields = {
        "deadlocks_detected",
        "aborts",
        "retries",
        "completed",
        "failed",
        "pending",
    }
    missing_metric_fields = metric_fields - set(report["metrics"].keys())
    require(
        not missing_metric_fields,
        "metrics missing fields: %s" % sorted(missing_metric_fields),
    )

    for field in metric_fields:
        value = report["metrics"][field]
        require(is_int(value) and value >= 0, "metrics.%s must be a non-negative integer" % field)

    metrics = report["metrics"]
    require(
        metrics["deadlocks_detected"] == len(report["deadlocks"]),
        "metrics.deadlocks_detected does not match deadlocks list length",
    )
    require(
        metrics["aborts"] == failed_action_count,
        "metrics.aborts does not match failed deadlock actions",
    )
    require(
        metrics["completed"] == task_status_counts["completed"],
        "metrics.completed does not match tasks",
    )
    require(
        metrics["failed"] == task_status_counts["failed"],
        "metrics.failed does not match tasks",
    )
    require(
        metrics["pending"] == task_status_counts["pending"],
        "metrics.pending does not match tasks",
    )
    require(
        metrics["completed"] + metrics["failed"] + metrics["pending"] == len(report["tasks"]),
        "metrics status totals do not equal task count",
    )

    sum_task_retries = sum(task["retries"] for task in report["tasks"])
    require(
        metrics["retries"] == sum_task_retries,
        "metrics.retries does not match total task retries",
    )

    completed_count = task_status_counts["completed"]
    failed_count = task_status_counts["failed"]
    pending_count = task_status_counts["pending"]

    if pending_count > 0:
        expected_status = "timeout"
    elif completed_count > 0 and failed_count > 0:
        expected_status = "partial"
    elif failed_count > 0 and completed_count == 0:
        expected_status = "failed"
    else:
        expected_status = "completed"

    require(
        report["status"] == expected_status,
        "report status %r does not match task counts (expected %r)"
        % (report["status"], expected_status),
    )


def run_valid(workspace, tmpdir, scenario, tag):
    proc, out_path = invoke_scenario(workspace, tmpdir, scenario, tag)

    require(
        proc.returncode == 0,
        "CLI exited with %d for %s; stderr=%s"
        % (proc.returncode, tag, decode(proc.stderr)[-1000:]),
    )
    require(out_path.exists(), "CLI did not create report for %s" % tag)

    raw = out_path.read_bytes()
    try:
        report = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise CheckError("report for %s is not valid UTF-8 JSON: %s" % (tag, exc))

    validate_report(report)
    return report, raw


def tasks_by_id(report):
    return {task["task_id"]: task for task in report["tasks"]}


def deadlock_for_cycle(report, expected_members):
    expected = set(expected_members)
    matches = [
        event
        for event in report["deadlocks"]
        if set(event["cycle"]) == expected
    ]
    require(
        len(matches) == 1,
        "expected exactly one deadlock event for cycle %s, found %d"
        % (sorted(expected), len(matches)),
    )
    return matches[0]


def main():
    if len(sys.argv) != 2:
        result = {
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    workspace = Path(sys.argv[1]).resolve()
    checks = []
    failures = []

    def add_check(name, fn):
        try:
            fn()
            checks.append({"name": name, "pass": True})
        except Exception as exc:
            checks.append({"name": name, "pass": False})
            failures.append("%s: %s: %s" % (name, type(exc).__name__, exc))

    def test_no_contention(workspace, tmpdir):
        scenario = {
            "tasks": [
                {
                    "task_id": "solo_one",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["resA"],
                },
                {
                    "task_id": "solo_two",
                    "priority": 2,
                    "max_retries": 0,
                    "locks": ["resB", "resC"],
                },
            ]
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "no_contention")
        tasks = tasks_by_id(report)

        require(report["status"] == "completed", "expected completed status")
        require(report["rounds"] == 2, "expected 2 rounds, got %r" % report["rounds"])
        require(report["deadlocks"] == [], "expected no deadlocks")
        require(report["metrics"]["deadlocks_detected"] == 0, "expected zero deadlocks detected")

        require(set(tasks) == {"solo_one", "solo_two"}, "unexpected task ids")
        require(tasks["solo_one"]["status"] == "completed", "solo_one not completed")
        require(tasks["solo_two"]["status"] == "completed", "solo_two not completed")
        require(tasks["solo_one"]["completed_round"] == 1, "solo_one should complete in round 1")
        require(tasks["solo_two"]["completed_round"] == 2, "solo_two should complete in round 2")
        require(tasks["solo_one"]["attempts"] == 1, "solo_one attempts should be 1")
        require(tasks["solo_two"]["attempts"] == 1, "solo_two attempts should be 1")
        require(report["metrics"]["completed"] == 2, "metrics.completed should be 2")
        require(report["metrics"]["failed"] == 0, "metrics.failed should be 0")
        require(report["metrics"]["pending"] == 0, "metrics.pending should be 0")

    def test_same_lock_priority(workspace, tmpdir):
        scenario = {
            "max_rounds": 10,
            "tasks": [
                {
                    "task_id": "low_priority",
                    "priority": 2,
                    "max_retries": 0,
                    "locks": ["shared"],
                },
                {
                    "task_id": "high_priority",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["shared"],
                },
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "same_lock_priority")
        tasks = tasks_by_id(report)

        require(report["status"] == "completed", "expected completed status")
        require(report["rounds"] == 2, "expected 2 rounds, got %r" % report["rounds"])
        require(report["deadlocks"] == [], "expected no deadlocks")
        require(tasks["high_priority"]["completed_round"] == 1, "priority-1 task must complete in round 1")
        require(tasks["low_priority"]["completed_round"] == 2, "priority-2 task must complete in round 2")
        require(tasks["high_priority"]["attempts"] == 1, "high priority attempts must be 1")
        require(tasks["low_priority"]["attempts"] == 1, "low priority attempts must be 1")

    def test_tie_request_order(workspace, tmpdir):
        scenario = {
            "max_rounds": 10,
            "tasks": [
                {
                    "task_id": "beta",
                    "priority": 5,
                    "max_retries": 0,
                    "locks": ["shared"],
                },
                {
                    "task_id": "alpha",
                    "priority": 5,
                    "max_retries": 0,
                    "locks": ["shared"],
                },
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "tie_request_order")
        tasks = tasks_by_id(report)

        require(tasks["alpha"]["completed_round"] == 1, "smaller task_id must win equal-priority request")
        require(tasks["beta"]["completed_round"] == 2, "larger task_id must wait one round")
        require(report["deadlocks"] == [], "expected no deadlocks")

    def test_deadlock_retry(workspace, tmpdir):
        scenario = {
            "max_rounds": 100,
            "tasks": [
                {
                    "task_id": "A",
                    "priority": 2,
                    "max_retries": 1,
                    "locks": ["r1", "r2"],
                },
                {
                    "task_id": "B",
                    "priority": 1,
                    "max_retries": 1,
                    "locks": ["r2", "r1"],
                },
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "deadlock_retry")
        tasks = tasks_by_id(report)

        require(report["status"] == "completed", "expected completed status")
        require(tasks["A"]["status"] == "completed", "A should complete after retry")
        require(tasks["B"]["status"] == "completed", "B should complete")
        require(tasks["A"]["attempts"] == 2, "A attempts should be 2")
        require(tasks["A"]["retries"] == 1, "A retries should be 1")
        require(tasks["B"]["attempts"] == 1, "B attempts should be 1")
        require(tasks["B"]["retries"] == 0, "B retries should be 0")
        require(report["metrics"]["retries"] == 1, "metrics.retries should be 1")
        require(report["metrics"]["deadlocks_detected"] == 1, "expected one deadlock")
        require(report["metrics"]["aborts"] == 0, "expected zero aborts")

        event = deadlock_for_cycle(report, {"A", "B"})
        require(event["round"] == 2, "deadlock should be detected in round 2")
        require(event["victim"] == "A", "A should be victim")
        require(event["action"] == "retry", "victim action should be retry")

    def test_deadlock_retry_exhausted(workspace, tmpdir):
        scenario = {
            "max_rounds": 100,
            "tasks": [
                {
                    "task_id": "A",
                    "priority": 2,
                    "max_retries": 0,
                    "locks": ["r1", "r2"],
                },
                {
                    "task_id": "B",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["r2", "r1"],
                },
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "deadlock_exhausted")
        tasks = tasks_by_id(report)

        require(report["status"] == "partial", "expected partial status")
        require(tasks["A"]["status"] == "failed", "A should fail")
        require(
            tasks["A"]["failed_reason"] == "deadlock_retry_exhausted",
            "A failed_reason mismatch: %r" % (tasks["A"]["failed_reason"],),
        )
        require(tasks["B"]["status"] == "completed", "B should complete after A releases locks")
        require(tasks["A"]["completed_round"] is None, "failed A must not have completed_round")
        require(report["metrics"]["deadlocks_detected"] == 1, "expected one deadlock")
        require(report["metrics"]["aborts"] == 1, "expected one abort")
        require(report["metrics"]["failed"] == 1, "expected one failed task")
        require(report["metrics"]["completed"] == 1, "expected one completed task")
        require(report["metrics"]["pending"] == 0, "expected no pending tasks")

        event = deadlock_for_cycle(report, {"A", "B"})
        require(event["round"] == 2, "deadlock should be detected in round 2")
        require(event["victim"] == "A", "A should be victim")
        require(event["action"] == "failed", "victim action should be failed")

    def test_three_task_cycle(workspace, tmpdir):
        scenario = {
            "max_rounds": 100,
            "tasks": [
                {
                    "task_id": "A",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["r1", "r2"],
                },
                {
                    "task_id": "B",
                    "priority": 2,
                    "max_retries": 0,
                    "locks": ["r2", "r3"],
                },
                {
                    "task_id": "C",
                    "priority": 3,
                    "max_retries": 0,
                    "locks": ["r3", "r1"],
                },
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "three_task_cycle")
        tasks = tasks_by_id(report)

        require(report["metrics"]["deadlocks_detected"] == 1, "expected one deadlock")
        event = deadlock_for_cycle(report, {"A", "B", "C"})
        require(event["victim"] == "C", "highest-priority-number task C should be victim")
        require(event["victim"] in event["cycle"], "victim must belong to cycle")
        require(event["action"] == "failed", "C has max_retries=0 and should fail")
        require(tasks["C"]["status"] == "failed", "C should be failed")
        require(tasks["A"]["status"] == "completed", "A should complete")
        require(tasks["B"]["status"] == "completed", "B should complete")
        require(report["status"] == "partial", "expected partial status")

    def test_multiple_disjoint_cycles(workspace, tmpdir):
        scenario = {
            "max_rounds": 100,
            "tasks": [
                {
                    "task_id": "A",
                    "priority": 2,
                    "max_retries": 0,
                    "locks": ["x1", "x2"],
                },
                {
                    "task_id": "B",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["x2", "x1"],
                },
                {
                    "task_id": "C",
                    "priority": 4,
                    "max_retries": 0,
                    "locks": ["y1", "y2"],
                },
                {
                    "task_id": "D",
                    "priority": 3,
                    "max_retries": 0,
                    "locks": ["y2", "y1"],
                },
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "multiple_cycles")

        require(
            report["metrics"]["deadlocks_detected"] == 2,
            "expected two deadlocks, got %r" % report["metrics"]["deadlocks_detected"],
        )
        require(len(report["deadlocks"]) == 2, "expected two deadlock records")

        first = deadlock_for_cycle(report, {"A", "B"})
        second = deadlock_for_cycle(report, {"C", "D"})
        require(first["victim"] == "A", "A should be victim in first cycle")
        require(second["victim"] == "C", "C should be victim in second cycle")
        require(first["action"] == "failed", "first victim should fail")
        require(second["action"] == "failed", "second victim should fail")
        require(report["metrics"]["aborts"] == 2, "expected two aborts")

    def test_equal_priority_victim_tiebreak(workspace, tmpdir):
        scenario = {
            "max_rounds": 100,
            "tasks": [
                {
                    "task_id": "alpha",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["r1", "r2"],
                },
                {
                    "task_id": "beta",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["r2", "r1"],
                },
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "victim_tiebreak")
        event = deadlock_for_cycle(report, {"alpha", "beta"})
        require(event["victim"] == "beta", "larger task_id must lose equal-priority victim selection")
        require(event["action"] == "failed", "victim action should be failed")

    def test_reentrant_lock(workspace, tmpdir):
        scenario = {
            "max_rounds": 10,
            "tasks": [
                {
                    "task_id": "reentrant",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["r", "r"],
                }
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "reentrant")
        task = tasks_by_id(report)["reentrant"]

        require(report["status"] == "completed", "expected completed status")
        require(task["status"] == "completed", "reentrant task should complete")
        require(task["completed_round"] == 2, "reentrant second lock request should consume round 2")
        require(task["attempts"] == 1, "reentrant task attempts should be 1")
        require(report["deadlocks"] == [], "reentrant lock must not create deadlock")

    def test_waiting_does_not_block_independent(workspace, tmpdir):
        scenario = {
            "max_rounds": 20,
            "tasks": [
                {
                    "task_id": "holder",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["shared", "holder_second"],
                },
                {
                    "task_id": "waiter",
                    "priority": 2,
                    "max_retries": 0,
                    "locks": ["shared"],
                },
                {
                    "task_id": "independent",
                    "priority": 3,
                    "max_retries": 0,
                    "locks": ["ind1", "ind2"],
                },
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "nonblocking_wait")
        tasks = tasks_by_id(report)

        require(report["deadlocks"] == [], "expected no deadlocks")
        require(tasks["holder"]["completed_round"] == 2, "holder should complete in round 2")
        require(
            tasks["independent"]["completed_round"] == 2,
            "independent task must continue progressing while waiter waits",
        )
        require(tasks["waiter"]["completed_round"] == 3, "waiter should complete in round 3")
        require(report["status"] == "completed", "all tasks should eventually complete")

    def test_timeout_pending(workspace, tmpdir):
        scenario = {
            "max_rounds": 1,
            "tasks": [
                {
                    "task_id": "quick",
                    "priority": 1,
                    "max_retries": 2,
                    "locks": ["quick_lock"],
                },
                {
                    "task_id": "slow",
                    "priority": 2,
                    "max_retries": 2,
                    "locks": ["slow1", "slow2"],
                },
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "timeout")
        tasks = tasks_by_id(report)

        require(report["status"] == "timeout", "pending task must make overall status timeout")
        require(report["rounds"] == 1, "timeout run should execute max_rounds=1 round")
        require(tasks["quick"]["status"] == "completed", "quick task should complete in round 1")
        require(tasks["slow"]["status"] == "pending", "slow task should be pending")
        require(tasks["slow"]["completed_round"] is None, "pending task must not have completed_round")
        require(tasks["slow"]["failed_reason"] is None, "pending task must not have failed_reason")
        require(report["metrics"]["pending"] == 1, "metrics.pending should be 1")
        require(report["metrics"]["completed"] == 1, "metrics.completed should be 1")

    def test_max_rounds_boundary(workspace, tmpdir):
        scenario = {
            "max_rounds": 2,
            "tasks": [
                {
                    "task_id": "boundary",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["b1", "b2"],
                }
            ],
        }
        report, _ = run_valid(workspace, tmpdir, scenario, "max_rounds_boundary")
        task = tasks_by_id(report)["boundary"]

        require(report["status"] == "completed", "completion on final allowed round must not be timeout")
        require(report["rounds"] == 2, "rounds should be 2")
        require(task["status"] == "completed", "task should complete exactly at max_rounds")
        require(task["completed_round"] == 2, "completed_round should be 2")
        require(report["metrics"]["pending"] == 0, "no task should be pending")

    def test_determinism(workspace, tmpdir):
        scenario = {
            "max_rounds": 100,
            "tasks": [
                {
                    "task_id": "A",
                    "priority": 2,
                    "max_retries": 0,
                    "locks": ["x1", "x2"],
                },
                {
                    "task_id": "B",
                    "priority": 1,
                    "max_retries": 0,
                    "locks": ["x2", "x1"],
                },
                {
                    "task_id": "C",
                    "priority": 4,
                    "max_retries": 0,
                    "locks": ["y1", "y2"],
                },
                {
                    "task_id": "D",
                    "priority": 3,
                    "max_retries": 0,
                    "locks": ["y2", "y1"],
                },
            ],
        }

        scenario_path = tmpdir / "determinism_scenario.json"
        out1 = tmpdir / "determinism_report_1.json"
        out2 = tmpdir / "determinism_report_2.json"
        write_json(scenario_path, scenario)

        proc1 = invoke_paths(workspace, scenario_path, out1)
        require(
            proc1.returncode == 0,
            "first deterministic run failed with rc=%d stderr=%s"
            % (proc1.returncode, decode(proc1.stderr)[-1000:]),
        )
        require(out1.exists(), "first deterministic run did not create output")

        proc2 = invoke_paths(workspace, scenario_path, out2)
        require(
            proc2.returncode == 0,
            "second deterministic run failed with rc=%d stderr=%s"
            % (proc2.returncode, decode(proc2.stderr)[-1000:]),
        )
        require(out2.exists(), "second deterministic run did not create output")

        bytes1 = out1.read_bytes()
        bytes2 = out2.read_bytes()
        require(bytes1 == bytes2, "repeated runs produced different bytes")

        report = json.loads(bytes2.decode("utf-8"))
        validate_report(report)

    def invalid_case(workspace, tmpdir, tag, scenario, precreate=None):
        scenario_path = tmpdir / (tag + "_scenario.json")
        out_path = tmpdir / (tag + "_report.json")
        write_json(scenario_path, scenario)

        if precreate is not None:
            out_path.write_bytes(precreate)

        proc = invoke_paths(workspace, scenario_path, out_path)
        require(
            proc.returncode == 2,
            "%s expected exit code 2, got %d; stderr=%s"
            % (tag, proc.returncode, decode(proc.stderr)[-1000:]),
        )

        if precreate is None:
            require(not out_path.exists(), "%s must not create output on invalid input" % tag)
        else:
            require(out_path.exists(), "%s removed pre-existing output" % tag)
            require(
                out_path.read_bytes() == precreate,
                "%s modified pre-existing output on invalid input" % tag,
            )

    def test_invalid_empty_task_id(workspace, tmpdir):
        invalid_case(
            workspace,
            tmpdir,
            "invalid_empty_task_id",
            {
                "max_rounds": 10,
                "tasks": [
                    {
                        "task_id": "",
                        "priority": 1,
                        "max_retries": 0,
                        "locks": ["r"],
                    }
                ],
            },
        )

    def test_invalid_duplicate_task_id(workspace, tmpdir):
        invalid_case(
            workspace,
            tmpdir,
            "invalid_duplicate_task_id",
            {
                "max_rounds": 10,
                "tasks": [
                    {
                        "task_id": "dup",
                        "priority": 1,
                        "max_retries": 0,
                        "locks": ["r1"],
                    },
                    {
                        "task_id": "dup",
                        "priority": 2,
                        "max_retries": 0,
                        "locks": ["r2"],
                    },
                ],
            },
        )

    def test_invalid_empty_locks_no_output(workspace, tmpdir):
        invalid_case(
            workspace,
            tmpdir,
            "invalid_empty_locks",
            {
                "max_rounds": 10,
                "tasks": [
                    {
                        "task_id": "empty_locks",
                        "priority": 1,
                        "max_retries": 0,
                        "locks": [],
                    }
                ],
            },
            precreate=b"SENTINEL_OUTPUT",
        )

    def test_invalid_max_rounds_zero(workspace, tmpdir):
        invalid_case(
            workspace,
            tmpdir,
            "invalid_max_rounds_zero",
            {
                "max_rounds": 0,
                "tasks": [
                    {
                        "task_id": "t",
                        "priority": 1,
                        "max_retries": 0,
                        "locks": ["r"],
                    }
                ],
            },
        )

    def test_invalid_max_rounds_negative(workspace, tmpdir):
        invalid_case(
            workspace,
            tmpdir,
            "invalid_max_rounds_negative",
            {
                "max_rounds": -3,
                "tasks": [
                    {
                        "task_id": "t",
                        "priority": 1,
                        "max_retries": 0,
                        "locks": ["r"],
                    }
                ],
            },
        )

    try:
        with tempfile.TemporaryDirectory(prefix="lock_coordinator_check_") as tmp:
            tmpdir = Path(tmp)

            add_check("no_contention_default_rounds", lambda: test_no_contention(workspace, tmpdir))
            add_check("same_lock_priority_order", lambda: test_same_lock_priority(workspace, tmpdir))
            add_check("equal_priority_task_id_request_order", lambda: test_tie_request_order(workspace, tmpdir))
            add_check("deadlock_victim_retry", lambda: test_deadlock_retry(workspace, tmpdir))
            add_check("deadlock_retry_exhausted_partial", lambda: test_deadlock_retry_exhausted(workspace, tmpdir))
            add_check("three_task_cycle_victim", lambda: test_three_task_cycle(workspace, tmpdir))
            add_check("multiple_disjoint_cycles", lambda: test_multiple_disjoint_cycles(workspace, tmpdir))
            add_check("equal_priority_victim_tiebreak", lambda: test_equal_priority_victim_tiebreak(workspace, tmpdir))
            add_check("reentrant_lock", lambda: test_reentrant_lock(workspace, tmpdir))
            add_check("waiting_does_not_block_independent", lambda: test_waiting_does_not_block_independent(workspace, tmpdir))
            add_check("timeout_marks_pending", lambda: test_timeout_pending(workspace, tmpdir))
            add_check("max_rounds_exact_boundary", lambda: test_max_rounds_boundary(workspace, tmpdir))
            add_check("repeat_run_byte_determinism", lambda: test_determinism(workspace, tmpdir))
            add_check("invalid_empty_task_id_exit2", lambda: test_invalid_empty_task_id(workspace, tmpdir))
            add_check("invalid_duplicate_task_id_exit2", lambda: test_invalid_duplicate_task_id(workspace, tmpdir))
            add_check("invalid_empty_locks_exit2_no_output_write", lambda: test_invalid_empty_locks_no_output(workspace, tmpdir))
            add_check("invalid_max_rounds_zero_exit2", lambda: test_invalid_max_rounds_zero(workspace, tmpdir))
            add_check("invalid_max_rounds_negative_exit2", lambda: test_invalid_max_rounds_negative(workspace, tmpdir))
    except Exception as exc:
        checks.append({"name": "test_harness", "pass": False})
        failures.append("test_harness: %s: %s" % (type(exc).__name__, exc))

    overall = bool(checks) and all(item["pass"] for item in checks) and not failures
    result = {
        "pass": overall,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if overall else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        result = {
            "pass": False,
            "checks": [],
            "failures": ["fatal: %s: %s" % (type(exc).__name__, exc)],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        sys.exit(1)
