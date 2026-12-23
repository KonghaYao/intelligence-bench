import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class OrchestratorTests(unittest.TestCase):
    def run_cli(self, plan, simulation):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan_path = root / "plan.json"
            sim_path = root / "sim.json"
            out_path = root / "report.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            sim_path.write_text(json.dumps(simulation), encoding="utf-8")

            process = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "migrate_orchestrator",
                    "run",
                    "--plan",
                    str(plan_path),
                    "--sim",
                    str(sim_path),
                    "--out",
                    str(out_path),
                ],
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )

            report_bytes = out_path.read_bytes() if out_path.exists() else None
            report = json.loads(report_bytes) if report_bytes is not None else None
            return process.returncode, report, report_bytes

    def test_transient_failure_is_reassigned_and_retried(self):
        plan = {
            "job_id": "job-1",
            "max_attempts": 3,
            "workers": ["w1", "w2"],
            "shards": [
                {
                    "shard_id": "s2",
                    "records": [{"key": "b", "value": "two", "version": 1}],
                },
                {
                    "shard_id": "s1",
                    "records": [{"key": "a", "value": "one", "version": 1}],
                },
            ],
        }
        simulation = {
            "faults": [
                {
                    "shard_id": "s1",
                    "attempt": 1,
                    "worker": "w1",
                    "kind": "transient",
                }
            ]
        }

        code, report, first_bytes = self.run_cli(plan, simulation)
        self.assertEqual(code, 0)
        self.assertIsNotNone(report)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["metrics"]["retries"], 1)
        self.assertEqual(report["metrics"]["reassignments"], 1)

        shard = next(item for item in report["shards"] if item["shard_id"] == "s1")
        self.assertEqual(shard["attempts"], 2)
        self.assertEqual(shard["history"][0]["worker"], "w1")
        self.assertEqual(shard["history"][0]["outcome"], "transient")
        self.assertEqual(shard["history"][1]["worker"], "w2")
        self.assertEqual(shard["history"][1]["outcome"], "success")

        code2, report2, second_bytes = self.run_cli(plan, simulation)
        self.assertEqual(code2, 0)
        self.assertEqual(report, report2)
        self.assertEqual(first_bytes, second_bytes)

    def test_permanent_failure_is_dead_lettered(self):
        plan = {
            "job_id": "job-2",
            "max_attempts": 3,
            "workers": ["w1", "w2"],
            "shards": [
                {"shard_id": "s1", "records": [{"key": "a", "value": 1, "version": 1}]},
                {"shard_id": "s2", "records": [{"key": "b", "value": 2, "version": 1}]},
            ],
        }
        simulation = {
            "faults": [
                {
                    "shard_id": "s1",
                    "attempt": 1,
                    "worker": "w1",
                    "kind": "permanent",
                }
            ]
        }
        code, report, _ = self.run_cli(plan, simulation)
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "partial")
        s1 = next(item for item in report["shards"] if item["shard_id"] == "s1")
        self.assertEqual(s1["status"], "dead_lettered")
        self.assertEqual(s1["attempts"], 1)
        self.assertIn("b", report["committed"])

    def test_ack_lost_retry_commits_once(self):
        plan = {
            "job_id": "job-3",
            "max_attempts": 3,
            "workers": ["w1", "w2"],
            "shards": [
                {"shard_id": "s1", "records": [{"key": "a", "value": 1, "version": 1}]}
            ],
        }
        simulation = {
            "faults": [
                {
                    "shard_id": "s1",
                    "attempt": 1,
                    "worker": "w1",
                    "kind": "ack_lost",
                }
            ]
        }
        code, report, _ = self.run_cli(plan, simulation)
        self.assertEqual(code, 0)
        self.assertEqual(report["metrics"]["dispatches"], 2)
        self.assertEqual(report["metrics"]["commits"], 1)
        self.assertEqual(list(report["committed"].keys()), ["a"])

    def test_same_version_conflict_isolated(self):
        plan = {
            "job_id": "job-4",
            "max_attempts": 2,
            "workers": ["w1", "w2"],
            "shards": [
                {
                    "shard_id": "s1",
                    "records": [
                        {"key": "shared", "value": "left", "version": 1},
                        {"key": "only1", "value": 1, "version": 1},
                    ],
                },
                {
                    "shard_id": "s2",
                    "records": [
                        {"key": "shared", "value": "right", "version": 1},
                        {"key": "only2", "value": 2, "version": 1},
                    ],
                },
            ],
        }
        code, report, _ = self.run_cli(plan, {"faults": []})
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "partial")
        self.assertNotIn("shared", report["committed"])
        self.assertIn("only1", report["committed"])
        self.assertIn("only2", report["committed"])
        self.assertEqual([item["key"] for item in report["conflicts"]], ["shared"])
        self.assertEqual([item["key"] for item in report["review_tasks"]], ["shared"])
        self.assertEqual(len(report["conflicts"][0]["candidates"]), 2)

    def test_higher_version_wins_and_is_recorded(self):
        plan = {
            "job_id": "job-5",
            "max_attempts": 2,
            "workers": ["w1", "w2"],
            "shards": [
                {"shard_id": "s1", "records": [{"key": "a", "value": "old", "version": 1}]},
                {"shard_id": "s2", "records": [{"key": "a", "value": "new", "version": 2}]},
            ],
        }
        code, report, _ = self.run_cli(plan, {"faults": []})
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["committed"]["a"]["value"], "new")
        self.assertEqual(report["committed"]["a"]["version"], 2)
        self.assertEqual(len(report["auto_resolved"]), 1)

    def test_invalid_attempt_returns_two_without_report(self):
        plan = {
            "job_id": "job-6",
            "max_attempts": 2,
            "workers": ["w1"],
            "shards": [{"shard_id": "s1", "records": []}],
        }
        simulation = {
            "faults": [
                {"shard_id": "s1", "attempt": 0, "worker": "w1", "kind": "transient"}
            ]
        }
        code, report, report_bytes = self.run_cli(plan, simulation)
        self.assertEqual(code, 2)
        self.assertIsNone(report)
        self.assertIsNone(report_bytes)

    def test_missing_shards_returns_two(self):
        plan = {
            "job_id": "job-7",
            "max_attempts": 2,
            "workers": ["w1"],
        }
        code, report, report_bytes = self.run_cli(plan, {"faults": []})
        self.assertEqual(code, 2)
        self.assertIsNone(report)
        self.assertIsNone(report_bytes)


if __name__ == "__main__":
    unittest.main()
