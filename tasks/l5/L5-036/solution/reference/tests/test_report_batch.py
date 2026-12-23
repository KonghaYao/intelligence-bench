import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ReportBatchTests(unittest.TestCase):
    def invoke(self, scenario: dict[str, Any] | str):
        with tempfile.TemporaryDirectory() as temp_dir:
            scenario_path = Path(temp_dir) / "scenario.json"
            output_path = Path(temp_dir) / "report.json"

            if isinstance(scenario, str):
                scenario_path.write_text(scenario, encoding="utf-8")
            else:
                scenario_path.write_text(
                    json.dumps(scenario, ensure_ascii=False), encoding="utf-8"
                )

            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "report_batch",
                    "run",
                    "--scenario",
                    str(scenario_path),
                    "--out",
                    str(output_path),
                ],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
            )

            report = None
            raw = None
            if output_path.exists():
                raw = output_path.read_bytes()
                report = json.loads(raw.decode("utf-8"))
            return proc, report, raw

    def test_initial_priority_dispatch_and_completion(self):
        scenario = {
            "batch_id": "basic",
            "lease_ttl": 10,
            "max_attempts": 3,
            "workers": ["w2", "w1"],
            "jobs": [
                {"job_id": "j2", "priority": 2, "output": "out2"},
                {"job_id": "j1", "priority": 1, "output": "out1"},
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
                },
            ],
        }
        proc, report, _ = self.invoke(scenario)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["stale_results"], [])

        jobs = {item["job_id"]: item for item in report["jobs"]}
        self.assertEqual(jobs["j1"]["accepted_attempt"], 1)
        self.assertEqual(jobs["j1"]["worker"], "w1")
        self.assertEqual(jobs["j1"]["output"], "out1")
        self.assertEqual(jobs["j2"]["accepted_attempt"], 1)
        self.assertEqual(jobs["j2"]["worker"], "w2")
        self.assertEqual(jobs["j2"]["output"], "out2")

        self.assertEqual(report["dispatches"][0]["worker"], "w1")
        self.assertEqual(report["dispatches"][1]["worker"], "w2")

    def test_lease_expiration_reassign_and_stale_completion(self):
        scenario = {
            "batch_id": "expiry",
            "lease_ttl": 2,
            "max_attempts": 3,
            "workers": ["w1", "w2"],
            "jobs": [{"job_id": "j1", "priority": 1, "output": "old"}],
            "events": [
                {"t": 3, "type": "tick"},
                {
                    "t": 3,
                    "type": "complete",
                    "worker": "w1",
                    "job": "j1",
                    "attempt": 1,
                    "output": "late",
                },
                {
                    "t": 4,
                    "type": "complete",
                    "worker": "w2",
                    "job": "j1",
                    "attempt": 2,
                    "output": "fresh",
                },
            ],
        }
        proc, report, _ = self.invoke(scenario)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["status"], "completed")
        job = report["jobs"][0]
        self.assertEqual(job["accepted_attempt"], 2)
        self.assertEqual(job["worker"], "w2")
        self.assertEqual(job["output"], "fresh")
        self.assertEqual(
            [item["outcome"] for item in job["history"]],
            ["lease_expired", "completed"],
        )
        self.assertEqual(len(report["stale_results"]), 1)
        self.assertEqual(report["stale_results"][0]["attempt"], 1)
        self.assertEqual(report["metrics"]["lease_expirations"], 1)
        self.assertEqual(report["metrics"]["reassignments"], 1)
        self.assertGreaterEqual(report["metrics"]["stale_ignored"], 1)

    def test_heartbeat_extends_lease(self):
        scenario = {
            "batch_id": "heartbeat",
            "lease_ttl": 2,
            "max_attempts": 3,
            "workers": ["w1"],
            "jobs": [{"job_id": "j1", "priority": 1, "output": "ok"}],
            "events": [
                {
                    "t": 2,
                    "type": "heartbeat",
                    "worker": "w1",
                    "job": "j1",
                    "attempt": 1,
                },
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
        proc, report, _ = self.invoke(scenario)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = report["jobs"][0]
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["accepted_attempt"], 1)
        self.assertEqual(report["metrics"]["lease_expirations"], 0)
        self.assertEqual(report["stale_results"], [])

    def test_worker_offline_reassigns_immediately(self):
        scenario = {
            "batch_id": "offline",
            "lease_ttl": 10,
            "max_attempts": 3,
            "workers": ["w1", "w2"],
            "jobs": [{"job_id": "j1", "priority": 1, "output": "ok"}],
            "events": [
                {"t": 1, "type": "worker_offline", "worker": "w1"},
                {
                    "t": 2,
                    "type": "complete",
                    "worker": "w2",
                    "job": "j1",
                    "attempt": 2,
                },
            ],
        }
        proc, report, _ = self.invoke(scenario)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = report["jobs"][0]
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["accepted_attempt"], 2)
        self.assertEqual(job["worker"], "w2")
        self.assertEqual(job["history"][0]["outcome"], "worker_offline")
        self.assertEqual(report["dispatches"][1]["worker"], "w2")

    def test_max_attempts_marks_job_and_batch_failed(self):
        scenario = {
            "batch_id": "failed",
            "lease_ttl": 0,
            "max_attempts": 2,
            "workers": ["w1"],
            "jobs": [{"job_id": "j1", "priority": 1, "output": "never"}],
            "events": [
                {"t": 1, "type": "tick"},
                {"t": 2, "type": "tick"},
            ],
        }
        proc, report, _ = self.invoke(scenario)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["status"], "failed")
        job = report["jobs"][0]
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["attempts"], 2)
        self.assertIsNone(job["accepted_attempt"])
        self.assertEqual(report["metrics"]["failed"], 1)
        self.assertEqual(report["metrics"]["lease_expirations"], 2)
        self.assertEqual(len(report["dispatches"]), 2)

    def test_duplicate_complete_is_stale_and_keeps_first_output(self):
        scenario = {
            "batch_id": "duplicate",
            "lease_ttl": 10,
            "max_attempts": 3,
            "workers": ["w1"],
            "jobs": [{"job_id": "j1", "priority": 1, "output": "default"}],
            "events": [
                {
                    "t": 1,
                    "type": "complete",
                    "worker": "w1",
                    "job": "j1",
                    "attempt": 1,
                    "output": "first",
                },
                {
                    "t": 2,
                    "type": "complete",
                    "worker": "w1",
                    "job": "j1",
                    "attempt": 1,
                    "output": "second",
                },
            ],
        }
        proc, report, _ = self.invoke(scenario)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        job = report["jobs"][0]
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["accepted_attempt"], 1)
        self.assertEqual(job["output"], "first")
        self.assertEqual(len(report["stale_results"]), 1)
        self.assertEqual(report["stale_results"][0]["reason"], "job_already_completed")

    def test_failed_attempt_avoids_failed_worker_when_possible(self):
        scenario = {
            "batch_id": "avoid",
            "lease_ttl": 10,
            "max_attempts": 3,
            "workers": ["w1", "w2"],
            "jobs": [{"job_id": "j1", "priority": 1, "output": "ok"}],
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
                    "t": 2,
                    "type": "complete",
                    "worker": "w2",
                    "job": "j1",
                    "attempt": 2,
                },
            ],
        }
        proc, report, _ = self.invoke(scenario)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(report["dispatches"][1]["worker"], "w2")
        self.assertEqual(report["dispatches"][1]["attempt"], 2)
        self.assertEqual(report["jobs"][0]["history"][0]["outcome"], "failed")

    def test_deterministic_output_and_invalid_scenario_exit_code(self):
        scenario = {
            "batch_id": "deterministic",
            "lease_ttl": 5,
            "max_attempts": 2,
            "workers": ["w2", "w1"],
            "jobs": [
                {"job_id": "j1", "priority": 1, "output": "a"},
                {"job_id": "j2", "priority": 1, "output": "b"},
            ],
            "events": [
                {"t": 1, "type": "tick"},
                {
                    "t": 2,
                    "type": "complete",
                    "worker": "w1",
                    "job": "j1",
                    "attempt": 1,
                },
            ],
        }
        first_proc, _, first_raw = self.invoke(scenario)
        second_proc, _, second_raw = self.invoke(scenario)
        self.assertEqual(first_proc.returncode, 0, first_proc.stderr)
        self.assertEqual(second_proc.returncode, 0, second_proc.stderr)
        self.assertEqual(first_raw, second_raw)

        invalid = {
            "batch_id": "bad",
            "lease_ttl": 5,
            "workers": ["w1"],
            "jobs": [],
            "events": [],
        }
        bad_proc, _, _ = self.invoke(invalid)
        self.assertEqual(bad_proc.returncode, 2)

        malformed_proc, _, _ = self.invoke("{not json")
        self.assertEqual(malformed_proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
