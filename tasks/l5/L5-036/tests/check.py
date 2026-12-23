import json
import os
import subprocess
import sys
import tempfile
import traceback


def main():
    results = []
    failures = []

    def check(name, fn):
        try:
            fn()
            results.append({"name": name, "pass": True})
        except Exception as exc:
            msg = f"{name}: {type(exc).__name__}: {exc}"
            failures.append(msg)
            results.append({"name": name, "pass": False})

    if len(sys.argv) != 2:
        output = {
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }
        print(json.dumps(output, ensure_ascii=False))
        sys.exit(1)

    workspace = os.path.abspath(sys.argv[1])

    with tempfile.TemporaryDirectory(prefix="report_batch_check_") as tmpdir:
        env = os.environ.copy()
        env["PYTHONPATH"] = workspace
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["TMPDIR"] = tmpdir

        def invoke(name, scenario, out_name=None, preexisting=None):
            scenario_path = os.path.join(tmpdir, f"{name}.scenario.json")
            if isinstance(scenario, str):
                with open(scenario_path, "w", encoding="utf-8") as f:
                    f.write(scenario)
            else:
                with open(scenario_path, "w", encoding="utf-8") as f:
                    json.dump(scenario, f, ensure_ascii=False)

            if out_name is None:
                out_path = os.path.join(tmpdir, f"{name}.report.json")
            else:
                out_path = os.path.join(tmpdir, out_name)

            if preexisting is not None:
                with open(out_path, "wb") as f:
                    f.write(preexisting)
            elif os.path.exists(out_path):
                os.remove(out_path)

            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "report_batch",
                    "run",
                    "--scenario",
                    scenario_path,
                    "--out",
                    out_path,
                ],
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            return proc, out_path

        def require(cond, msg):
            if not cond:
                raise AssertionError(msg)

        def validate_report_shape(report, expected_batch_id=None):
            require(isinstance(report, dict), "report must be a JSON object")
            for key in (
                "batch_id",
                "status",
                "jobs",
                "dispatches",
                "stale_results",
                "metrics",
            ):
                require(key in report, f"missing top-level field: {key}")

            if expected_batch_id is not None:
                require(
                    report["batch_id"] == expected_batch_id,
                    f"batch_id mismatch: {report['batch_id']!r}",
                )

            require(
                report["status"] in ("completed", "failed", "partial"),
                f"invalid report status: {report['status']!r}",
            )
            require(isinstance(report["jobs"], list), "jobs must be a list")
            require(
                isinstance(report["dispatches"], list),
                "dispatches must be a list",
            )
            require(
                isinstance(report["stale_results"], list),
                "stale_results must be a list",
            )
            require(isinstance(report["metrics"], dict), "metrics must be an object")

            metric_names = (
                "dispatches",
                "lease_expirations",
                "reassignments",
                "stale_ignored",
                "completed",
                "failed",
            )
            metrics = report["metrics"]
            for key in metric_names:
                require(key in metrics, f"missing metric: {key}")
                require(
                    isinstance(metrics[key], int) and not isinstance(metrics[key], bool),
                    f"metric {key} must be an integer",
                )
                require(metrics[key] >= 0, f"metric {key} must be nonnegative")

            require(
                metrics["dispatches"] == len(report["dispatches"]),
                "metrics.dispatches must equal len(dispatches)",
            )
            require(
                metrics["stale_ignored"] == len(report["stale_results"]),
                "metrics.stale_ignored must equal len(stale_results)",
            )

            allowed_outcomes = {
                "completed",
                "failed",
                "lease_expired",
                "worker_offline",
                "active",
            }
            seen_job_ids = set()
            completed_count = 0
            failed_count = 0
            for job in report["jobs"]:
                require(isinstance(job, dict), "each job entry must be an object")
                for key in (
                    "job_id",
                    "status",
                    "attempts",
                    "accepted_attempt",
                    "worker",
                    "output",
                    "history",
                ):
                    require(key in job, f"job entry missing field: {key}")
                require(isinstance(job["job_id"], str), "job_id must be a string")
                require(
                    job["job_id"] not in seen_job_ids,
                    f"duplicate job_id in report: {job['job_id']}",
                )
                seen_job_ids.add(job["job_id"])
                require(isinstance(job["status"], str), "job status must be a string")
                require(
                    isinstance(job["attempts"], int)
                    and not isinstance(job["attempts"], bool)
                    and job["attempts"] >= 0,
                    "job attempts must be a nonnegative integer",
                )
                require(isinstance(job["history"], list), "history must be a list")
                require(
                    len(job["history"]) == job["attempts"],
                    f"job {job['job_id']} history length must equal attempts",
                )

                attempts_seen = set()
                for item in job["history"]:
                    require(isinstance(item, dict), "history item must be an object")
                    for key in ("attempt", "worker", "outcome"):
                        require(key in item, f"history item missing field: {key}")
                    require(
                        isinstance(item["attempt"], int)
                        and not isinstance(item["attempt"], bool)
                        and item["attempt"] >= 1,
                        "history attempt must be a positive integer",
                    )
                    require(
                        item["attempt"] not in attempts_seen,
                        f"duplicate attempt in history for job {job['job_id']}",
                    )
                    attempts_seen.add(item["attempt"])
                    require(
                        item["outcome"] in allowed_outcomes,
                        f"invalid history outcome: {item['outcome']!r}",
                    )

                if job["status"] == "completed":
                    completed_count += 1
                elif job["status"] == "failed":
                    failed_count += 1

            require(
                metrics["completed"] == completed_count,
                "metrics.completed does not equal completed job count",
            )
            require(
                metrics["failed"] == failed_count,
                "metrics.failed does not equal failed job count",
            )

        def run_ok(name, scenario):
            proc, out_path = invoke(name, scenario)
            stderr = (proc.stderr or "").strip()
            stdout = (proc.stdout or "").strip()
            require(
                proc.returncode == 0,
                f"CLI exit code {proc.returncode}, stdout={stdout!r}, stderr={stderr!r}",
            )
            require(
                os.path.isfile(out_path),
                f"CLI did not create output file {out_path}",
            )
            with open(out_path, "r", encoding="utf-8") as f:
                report = json.load(f)
            batch_id = scenario.get("batch_id") if isinstance(scenario, dict) else None
            validate_report_shape(report, batch_id)
            return report

        def jobs_map(report):
            return {j["job_id"]: j for j in report["jobs"]}

        def history_map(job):
            return {
                h["attempt"]: {
                    "worker": h["worker"],
                    "outcome": h["outcome"],
                }
                for h in job["history"]
            }

        # 1. Initial dispatch ordering, successful completions, default/explicit output.
        def test_basic():
            scenario = {
                "batch_id": "basic",
                "lease_ttl": 10,
                "max_attempts": 3,
                "workers": ["w2", "w1"],
                "jobs": [
                    {"job_id": "j2", "priority": 1, "output": "default-j2"},
                    {"job_id": "j1", "priority": 1, "output": "default-j1"},
                ],
                "events": [
                    {
                        "t": 1,
                        "type": "complete",
                        "worker": "w1",
                        "job": "j1",
                        "attempt": 1,
                    },
                    {
                        "t": 2,
                        "type": "complete",
                        "worker": "w2",
                        "job": "j2",
                        "attempt": 1,
                        "output": "explicit-j2",
                    },
                ],
            }
            report = run_ok("basic", scenario)
            require(report["status"] == "completed", "report status must be completed")
            jm = jobs_map(report)
            require(set(jm.keys()) == {"j1", "j2"}, "unexpected job set")

            j1 = jm["j1"]
            require(j1["status"] == "completed", "j1 must be completed")
            require(j1["attempts"] == 1, "j1 must have 1 attempt")
            require(j1["accepted_attempt"] == 1, "j1 accepted_attempt must be 1")
            require(j1["worker"] == "w1", "j1 must be assigned to w1")
            require(j1["output"] == "default-j1", "j1 default output mismatch")
            h1 = history_map(j1)
            require(
                h1 == {1: {"worker": "w1", "outcome": "completed"}},
                f"unexpected j1 history: {j1['history']!r}",
            )

            j2 = jm["j2"]
            require(j2["status"] == "completed", "j2 must be completed")
            require(j2["attempts"] == 1, "j2 must have 1 attempt")
            require(j2["accepted_attempt"] == 1, "j2 accepted_attempt must be 1")
            require(j2["worker"] == "w2", "j2 must be assigned to w2")
            require(j2["output"] == "explicit-j2", "j2 explicit output mismatch")
            h2 = history_map(j2)
            require(
                h2 == {1: {"worker": "w2", "outcome": "completed"}},
                f"unexpected j2 history: {j2['history']!r}",
            )

            require(report["stale_results"] == [], "stale_results must be empty")
            m = report["metrics"]
            require(m["dispatches"] == 2, "metrics.dispatches must be 2")
            require(m["lease_expirations"] == 0, "lease_expirations must be 0")
            require(m["reassignments"] == 0, "reassignments must be 0")
            require(m["stale_ignored"] == 0, "stale_ignored must be 0")
            require(m["completed"] == 2, "completed metric must be 2")
            require(m["failed"] == 0, "failed metric must be 0")

        # 2. Strict lease expiry, reassignment, and late stale completion isolation.
        def test_expiry_stale():
            scenario = {
                "batch_id": "expiry-stale",
                "lease_ttl": 2,
                "max_attempts": 3,
                "workers": ["w1", "w2"],
                "jobs": [{"job_id": "j1", "priority": 1, "output": "default"}],
                "events": [
                    {"t": 3, "type": "tick"},
                    {
                        "t": 4,
                        "type": "complete",
                        "worker": "w1",
                        "job": "j1",
                        "attempt": 1,
                        "output": "late-bad",
                    },
                    {
                        "t": 5,
                        "type": "complete",
                        "worker": "w2",
                        "job": "j1",
                        "attempt": 2,
                        "output": "accepted-good",
                    },
                ],
            }
            report = run_ok("expiry_stale", scenario)
            require(report["status"] == "completed", "report status must be completed")
            job = jobs_map(report)["j1"]
            require(job["status"] == "completed", "j1 must be completed")
            require(job["attempts"] == 2, "j1 must have 2 attempts")
            require(job["accepted_attempt"] == 2, "accepted_attempt must be 2")
            require(job["worker"] == "w2", "final worker must be w2")
            require(job["output"] == "accepted-good", "wrong accepted output")

            h = history_map(job)
            require(
                h
                == {
                    1: {"worker": "w1", "outcome": "lease_expired"},
                    2: {"worker": "w2", "outcome": "completed"},
                },
                f"unexpected history: {job['history']!r}",
            )
            require(
                len(report["stale_results"]) >= 1,
                "late completion must be written to stale_results",
            )
            m = report["metrics"]
            require(m["dispatches"] == 2, "dispatches must be 2")
            require(m["lease_expirations"] == 1, "lease_expirations must be 1")
            require(m["reassignments"] == 1, "reassignments must be 1")
            require(m["stale_ignored"] >= 1, "stale_ignored must be >= 1")
            require(m["completed"] == 1, "completed must be 1")
            require(m["failed"] == 0, "failed must be 0")

        # 3a. Heartbeat extends lease; exact equality is not expiry.
        def test_heartbeat_boundary():
            scenario = {
                "batch_id": "heartbeat-boundary",
                "lease_ttl": 2,
                "max_attempts": 2,
                "workers": ["w1"],
                "jobs": [{"job_id": "j1", "priority": 1, "output": "ok"}],
                "events": [
                    {"t": 2, "type": "tick"},
                    {
                        "t": 2,
                        "type": "heartbeat",
                        "worker": "w1",
                        "job": "j1",
                        "attempt": 1,
                    },
                    {"t": 3, "type": "tick"},
                    {"t": 4, "type": "tick"},
                    {
                        "t": 4,
                        "type": "complete",
                        "worker": "w1",
                        "job": "j1",
                        "attempt": 1,
                    },
                ],
            }
            report = run_ok("heartbeat_boundary", scenario)
            require(report["status"] == "completed", "report status must be completed")
            job = jobs_map(report)["j1"]
            require(job["status"] == "completed", "j1 must be completed")
            require(job["attempts"] == 1, "heartbeat must prevent expiry/retry")
            require(job["accepted_attempt"] == 1, "accepted_attempt must be 1")
            require(
                history_map(job)
                == {1: {"worker": "w1", "outcome": "completed"}},
                "unexpected heartbeat history",
            )
            require(
                report["metrics"]["lease_expirations"] == 0,
                "no lease expiration should occur",
            )

        # 3b. worker_offline immediately removes lease; no dispatch while offline;
        # worker_ready immediately re-enables dispatch.
        def test_offline_ready():
            scenario = {
                "batch_id": "offline-ready",
                "lease_ttl": 100,
                "max_attempts": 2,
                "workers": ["w1", "w2"],
                "jobs": [
                    {"job_id": "j1", "priority": 1, "output": "o1"},
                    {"job_id": "j2", "priority": 2, "output": "o2"},
                    {"job_id": "j3", "priority": 3, "output": "o3"},
                    {"job_id": "j4", "priority": 4, "output": "o4"},
                ],
                "events": [
                    {"t": 1, "type": "worker_offline", "worker": "w1"},
                    {"t": 2, "type": "tick"},
                    {
                        "t": 3,
                        "type": "complete",
                        "worker": "w2",
                        "job": "j2",
                        "attempt": 1,
                    },
                    {
                        "t": 4,
                        "type": "complete",
                        "worker": "w2",
                        "job": "j1",
                        "attempt": 2,
                    },
                    {"t": 5, "type": "tick"},
                    {"t": 6, "type": "worker_ready", "worker": "w1"},
                    {
                        "t": 7,
                        "type": "complete",
                        "worker": "w2",
                        "job": "j3",
                        "attempt": 1,
                    },
                    {
                        "t": 7,
                        "type": "complete",
                        "worker": "w1",
                        "job": "j4",
                        "attempt": 1,
                    },
                ],
            }
            report = run_ok("offline_ready", scenario)
            require(report["status"] == "completed", "report status must be completed")
            jm = jobs_map(report)

            j1 = jm["j1"]
            require(j1["status"] == "completed", "j1 must be completed")
            require(j1["attempts"] == 2, "j1 must have 2 attempts")
            require(j1["accepted_attempt"] == 2, "j1 accepted_attempt must be 2")
            require(j1["worker"] == "w2", "j1 retry must run on w2")
            require(
                history_map(j1)
                == {
                    1: {"worker": "w1", "outcome": "worker_offline"},
                    2: {"worker": "w2", "outcome": "completed"},
                },
                f"unexpected j1 history: {j1['history']!r}",
            )

            for jid, worker in (("j2", "w2"), ("j3", "w2"), ("j4", "w1")):
                job = jm[jid]
                require(job["status"] == "completed", f"{jid} must be completed")
                require(job["attempts"] == 1, f"{jid} must have 1 attempt")
                require(job["accepted_attempt"] == 1, f"{jid} accepted_attempt must be 1")
                require(job["worker"] == worker, f"{jid} final worker mismatch")

            m = report["metrics"]
            require(m["dispatches"] == 5, "offline-ready dispatches must be 5")
            require(m["reassignments"] == 1, "offline-ready reassignments must be 1")
            require(m["lease_expirations"] == 0, "lease_expirations must be 0")
            require(m["stale_ignored"] == 0, "stale_ignored must be 0")
            require(m["completed"] == 4, "completed must be 4")
            require(m["failed"] == 0, "failed must be 0")

        # 4. max_attempts exhaustion by repeated lease expiry.
        def test_max_attempts_expiry():
            scenario = {
                "batch_id": "max-expiry",
                "lease_ttl": 1,
                "max_attempts": 2,
                "workers": ["w1"],
                "jobs": [{"job_id": "j1", "priority": 1, "output": "never"}],
                "events": [
                    {"t": 2, "type": "tick"},
                    {"t": 4, "type": "tick"},
                    {"t": 5, "type": "tick"},
                ],
            }
            report = run_ok("max_expiry", scenario)
            require(report["status"] == "failed", "report status must be failed")
            job = jobs_map(report)["j1"]
            require(job["status"] == "failed", "j1 must be failed")
            require(job["attempts"] == 2, "j1 must have exactly max attempts")
            require(
                history_map(job)
                == {
                    1: {"worker": "w1", "outcome": "lease_expired"},
                    2: {"worker": "w1", "outcome": "lease_expired"},
                },
                f"unexpected failed history: {job['history']!r}",
            )
            m = report["metrics"]
            require(m["dispatches"] == 2, "must not dispatch beyond max_attempts")
            require(m["lease_expirations"] == 2, "lease_expirations must be 2")
            require(m["reassignments"] == 1, "reassignments must be 1")
            require(m["completed"] == 0, "completed must be 0")
            require(m["failed"] == 1, "failed must be 1")

        # Mixed completed/failed produces partial status; valid fail is terminal at max.
        def test_partial_status_and_fail():
            scenario = {
                "batch_id": "partial-fail",
                "lease_ttl": 100,
                "max_attempts": 1,
                "workers": ["w1", "w2"],
                "jobs": [
                    {"job_id": "j1", "priority": 1, "output": "o1"},
                    {"job_id": "j2", "priority": 2, "output": "o2"},
                ],
                "events": [
                    {
                        "t": 1,
                        "type": "fail",
                        "worker": "w1",
                        "job": "j1",
                        "attempt": 1,
                        "error": "boom",
                    },
                    {
                        "t": 1,
                        "type": "complete",
                        "worker": "w2",
                        "job": "j2",
                        "attempt": 1,
                    },
                ],
            }
            report = run_ok("partial_fail", scenario)
            require(report["status"] == "partial", "report status must be partial")
            jm = jobs_map(report)
            require(jm["j1"]["status"] == "failed", "j1 must be failed")
            require(jm["j1"]["attempts"] == 1, "j1 must have 1 attempt")
            require(
                history_map(jm["j1"])
                == {1: {"worker": "w1", "outcome": "failed"}},
                "unexpected j1 fail history",
            )
            require(jm["j2"]["status"] == "completed", "j2 must be completed")
            require(report["metrics"]["completed"] == 1, "completed must be 1")
            require(report["metrics"]["failed"] == 1, "failed must be 1")
            require(report["metrics"]["dispatches"] == 2, "dispatches must be 2")
            require(
                report["metrics"]["reassignments"] == 0,
                "reassignments must be 0",
            )

        # 5. Duplicate complete after acceptance is stale; input time ordering is tested.
        def test_duplicate_and_order():
            scenario = {
                "batch_id": "duplicate-order",
                "lease_ttl": 100,
                "max_attempts": 3,
                "workers": ["w1"],
                "jobs": [{"job_id": "j1", "priority": 1, "output": "default"}],
                "events": [
                    {
                        "t": 2,
                        "type": "complete",
                        "worker": "w1",
                        "job": "j1",
                        "attempt": 1,
                        "output": "late-duplicate",
                    },
                    {
                        "t": 1,
                        "type": "complete",
                        "worker": "w1",
                        "job": "j1",
                        "attempt": 1,
                        "output": "first-accepted",
                    },
                ],
            }
            report = run_ok("duplicate_order", scenario)
            require(report["status"] == "completed", "report status must be completed")
            job = jobs_map(report)["j1"]
            require(job["status"] == "completed", "j1 must be completed")
            require(job["accepted_attempt"] == 1, "accepted_attempt must stay 1")
            require(
                job["output"] == "first-accepted",
                "first event in (t, input order) must be accepted",
            )
            require(job["attempts"] == 1, "duplicate complete must not add attempts")
            require(
                len(job["history"]) == 1,
                "duplicate complete must not add history entries",
            )
            require(
                len(report["stale_results"]) == 1,
                "duplicate complete must create exactly one stale result",
            )
            m = report["metrics"]
            require(m["stale_ignored"] == 1, "stale_ignored must be 1")
            require(m["completed"] == 1, "completed must be 1")

        # 6. Retry avoids previous failed worker when another idle worker exists.
        def test_retry_preference():
            scenario = {
                "batch_id": "retry-preference",
                "lease_ttl": 100,
                "max_attempts": 2,
                "workers": ["w1", "w2"],
                "jobs": [{"job_id": "j1", "priority": 1, "output": "final"}],
                "events": [
                    {
                        "t": 1,
                        "type": "fail",
                        "worker": "w1",
                        "job": "j1",
                        "attempt": 1,
                        "error": "bad",
                    },
                    {
                        "t": 2,
                        "type": "complete",
                        "worker": "w2",
                        "job": "j1",
                        "attempt": 2,
                    },
                ],
            }
            report = run_ok("retry_preference", scenario)
            require(report["status"] == "completed", "report status must be completed")
            job = jobs_map(report)["j1"]
            require(job["status"] == "completed", "j1 must be completed")
            require(job["attempts"] == 2, "j1 must have 2 attempts")
            require(job["accepted_attempt"] == 2, "accepted_attempt must be 2")
            require(job["worker"] == "w2", "retry must avoid w1 and use w2")
            require(
                history_map(job)
                == {
                    1: {"worker": "w1", "outcome": "failed"},
                    2: {"worker": "w2", "outcome": "completed"},
                },
                f"unexpected retry history: {job['history']!r}",
            )
            m = report["metrics"]
            require(m["dispatches"] == 2, "dispatches must be 2")
            require(m["reassignments"] == 1, "reassignments must be 1")
            require(m["stale_ignored"] == 0, "stale_ignored must be 0")

        # history outcome "active" and report partial status for unfinished work.
        def test_active_partial():
            scenario = {
                "batch_id": "active-partial",
                "lease_ttl": 100,
                "max_attempts": 2,
                "workers": ["w1"],
                "jobs": [{"job_id": "j1", "priority": 1, "output": "o"}],
                "events": [{"t": 1, "type": "tick"}],
            }
            report = run_ok("active_partial", scenario)
            require(report["status"] == "partial", "active job must yield partial status")
            job = jobs_map(report)["j1"]
            require(job["attempts"] == 1, "active job must have 1 attempt")
            require(
                history_map(job)
                == {1: {"worker": "w1", "outcome": "active"}},
                f"unexpected active history: {job['history']!r}",
            )
            require(report["metrics"]["completed"] == 0, "completed must be 0")
            require(report["metrics"]["failed"] == 0, "failed must be 0")

        # Repeated runs must be byte-for-byte identical.
        def test_determinism():
            scenario = {
                "batch_id": "determinism",
                "lease_ttl": 2,
                "max_attempts": 3,
                "workers": ["w2", "w1"],
                "jobs": [
                    {"job_id": "j2", "priority": 2, "output": "o2"},
                    {"job_id": "j1", "priority": 1, "output": "o1"},
                ],
                "events": [
                    {"t": 3, "type": "tick"},
                    {
                        "t": 4,
                        "type": "complete",
                        "worker": "w2",
                        "job": "j2",
                        "attempt": 1,
                        "output": "stale",
                    },
                    {
                        "t": 4,
                        "type": "complete",
                        "worker": "w1",
                        "job": "j1",
                        "attempt": 2,
                        "output": "good",
                    },
                ],
            }
            p1, o1 = invoke("determinism_1", scenario, out_name="determinism_1.report.json")
            p2, o2 = invoke("determinism_2", scenario, out_name="determinism_2.report.json")
            require(
                p1.returncode == 0,
                f"first deterministic run failed: {p1.stderr!r}",
            )
            require(
                p2.returncode == 0,
                f"second deterministic run failed: {p2.stderr!r}",
            )
            require(os.path.isfile(o1), "first deterministic output missing")
            require(os.path.isfile(o2), "second deterministic output missing")
            with open(o1, "rb") as f:
                b1 = f.read()
            with open(o2, "rb") as f:
                b2 = f.read()
            require(b1 == b2, "repeated runs did not produce identical bytes")

        # Invalid scenarios must exit 2 and must not create output.
        def test_invalid_malformed():
            proc, out_path = invoke("invalid_malformed", "{ definitely-not-json")
            require(proc.returncode == 2, f"expected exit 2, got {proc.returncode}")
            require(
                not os.path.exists(out_path),
                "malformed input must not create output file",
            )

        def test_invalid_missing_required():
            scenario = {
                "batch_id": "missing-jobs",
                "lease_ttl": 5,
                "max_attempts": 2,
                "workers": ["w1"],
                "events": [],
            }
            proc, out_path = invoke("invalid_missing", scenario)
            require(proc.returncode == 2, f"expected exit 2, got {proc.returncode}")
            require(
                not os.path.exists(out_path),
                "missing required fields must not create output file",
            )

        def test_invalid_unknown_event():
            scenario = {
                "batch_id": "unknown-event",
                "lease_ttl": 5,
                "max_attempts": 2,
                "workers": ["w1"],
                "jobs": [{"job_id": "j1", "priority": 1, "output": "o"}],
                "events": [{"t": 1, "type": "totally_unknown_event"}],
            }
            proc, out_path = invoke("invalid_unknown_event", scenario)
            require(proc.returncode == 2, f"expected exit 2, got {proc.returncode}")
            require(
                not os.path.exists(out_path),
                "unknown event must not create output file",
            )

        def test_invalid_leaves_existing_output():
            scenario = {
                "batch_id": "invalid-keep-output",
                "lease_ttl": 5,
                "max_attempts": 2,
                "workers": ["w1"],
                "jobs": [{"job_id": "j1", "priority": 1, "output": "o"}],
                "events": [{"t": 1, "type": "unknown"}],
            }
            sentinel = b"DO-NOT-TOUCH"
            proc, out_path = invoke(
                "invalid_keep", scenario, preexisting=sentinel
            )
            require(proc.returncode == 2, f"expected exit 2, got {proc.returncode}")
            require(os.path.isfile(out_path), "pre-existing output file disappeared")
            with open(out_path, "rb") as f:
                actual = f.read()
            require(
                actual == sentinel,
                "failed run modified pre-existing output file",
            )

        def test_tests_directory_present():
            tests_dir = os.path.join(workspace, "tests")
            require(os.path.isdir(tests_dir), "tests/ directory is missing")
            found = False
            for _, _, files in os.walk(tests_dir):
                if files:
                    found = True
                    break
            require(found, "tests/ directory must contain self-tests")

        check("basic_dispatch_complete", test_basic)
        check("lease_expiry_reassignment_stale", test_expiry_stale)
        check("heartbeat_extends_lease_boundary", test_heartbeat_boundary)
        check("worker_offline_and_ready", test_offline_ready)
        check("max_attempts_expiry_fails", test_max_attempts_expiry)
        check("partial_status_and_valid_fail", test_partial_status_and_fail)
        check("duplicate_complete_and_event_order", test_duplicate_and_order)
        check("retry_avoids_previous_worker", test_retry_preference)
        check("active_history_and_partial", test_active_partial)
        check("determinism_repeat_bytes", test_determinism)
        check("invalid_malformed_json", test_invalid_malformed)
        check("invalid_missing_required", test_invalid_missing_required)
        check("invalid_unknown_event", test_invalid_unknown_event)
        check("invalid_preserves_existing_output", test_invalid_leaves_existing_output)
        check("tests_directory_present", test_tests_directory_present)

    passed = all(item["pass"] for item in results)
    output = {
        "pass": passed,
        "checks": results,
        "failures": failures,
    }
    print(json.dumps(output, ensure_ascii=False))
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        final = {
            "pass": False,
            "checks": [],
            "failures": [
                f"checker crashed: {type(exc).__name__}: {exc}",
                traceback.format_exc(),
            ],
        }
        print(json.dumps(final, ensure_ascii=False))
        sys.exit(1)
