import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_cli(*args):
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "ciplan", *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def write_event(directory, run_id, date, jobs):
    events = Path(directory) / "events"
    events.mkdir(parents=True, exist_ok=True)
    event = {
        "run_id": run_id,
        "date": date,
        "policy_snapshot": "p1",
        "runner_capacity": {"default": 4, "integration": 2, "e2e": 1},
        "jobs": jobs,
    }
    (events / f"{run_id}.json").write_text(json.dumps(event), encoding="utf-8")


def event_job(job_id, base_duration, suite="core", depends_on=None, failure=None, cache=None, inputs=None):
    return {
        "id": job_id,
        "suite": suite,
        "depends_on": depends_on or [],
        "base_duration_sec": base_duration,
        "cache": cache or {"enabled": False, "key_inputs": [], "restore_sec": 10},
        "inputs": inputs or {"ci_timestamp": "t"},
        "failure": failure,
    }


class RegressionTests(unittest.TestCase):
    def test_deterministic_failure_not_retried_and_transient_once(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = [
                event_job("det-fail", 100, failure={"kind": "deterministic"}),
                event_job("flaky-job", 100, failure={"kind": "transient"}),
            ]
            write_event(td, "reg-retry-1", "2025-04-01", jobs)
            proc = run_cli("replay", td)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["retries"], 1)
            self.assertEqual(data["failures"], 1)

    def test_cache_key_ignores_volatile_metadata_and_invalidates_on_source_change(self):
        with tempfile.TemporaryDirectory() as td:
            cache = {"enabled": True, "key_inputs": ["source_hash", "deps_hash"], "restore_sec": 20}
            write_event(
                td,
                "reg-cache-1",
                "2025-04-01",
                [event_job("build", 120, cache=cache, inputs={"source_hash": "s1", "deps_hash": "d1", "ci_timestamp": "t1"})],
            )
            write_event(
                td,
                "reg-cache-2",
                "2025-04-02",
                [event_job("build", 120, cache=cache, inputs={"source_hash": "s1", "deps_hash": "d1", "ci_timestamp": "t2"})],
            )
            write_event(
                td,
                "reg-cache-3",
                "2025-04-03",
                [event_job("build", 120, cache=cache, inputs={"source_hash": "s2", "deps_hash": "d1", "ci_timestamp": "t3"})],
            )
            proc = run_cli("replay", td)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["cache_hits"], 1)
            self.assertEqual(data["cache_misses"], 2)
            self.assertEqual(data["cache_violations"], 0)

    def test_plan_enforces_parallelism_suite_caps_and_timeout_margin(self):
        with tempfile.TemporaryDirectory() as td:
            jobs_doc = {
                "pipeline": "reg-plan",
                "jobs": [
                    {"id": "int-1", "suite": "integration", "depends_on": [], "duration_sec": 200},
                    {"id": "int-2", "suite": "integration", "depends_on": [], "duration_sec": 200},
                    {"id": "int-3", "suite": "integration", "depends_on": [], "duration_sec": 200},
                    {"id": "long-core", "suite": "core", "depends_on": [], "duration_sec": 400},
                ],
            }
            path = Path(td) / "jobs.json"
            path.write_text(json.dumps(jobs_doc), encoding="utf-8")
            proc = run_cli("plan", "--jobs", str(path))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            plan = json.loads(proc.stdout)
            self.assertLessEqual(plan["policy"]["max_parallel"], 4)
            schedule = plan["schedule"]
            points = sorted({item["start_sec"] for item in schedule})
            max_int = 0
            for point in points:
                active = sum(
                    1
                    for item in schedule
                    if item["start_sec"] <= point < item["end_sec"]
                    and item["id"].startswith("int-")
                )
                max_int = max(max_int, active)
            self.assertLessEqual(max_int, 2)
            long_job = next(job for job in plan["jobs"] if job["id"] == "long-core")
            self.assertGreaterEqual(long_job["effective_timeout_sec"], 600)

    def test_long_job_not_timed_out_in_replay(self):
        with tempfile.TemporaryDirectory() as td:
            write_event(
                td,
                "reg-timeout-1",
                "2025-04-01",
                [event_job("heavy-job", 500, suite="integration")],
            )
            proc = run_cli("replay", td)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["timeouts"], 0)
            self.assertEqual(data["failures"], 0)
            self.assertEqual(data["retries"], 0)


if __name__ == "__main__":
    unittest.main()
