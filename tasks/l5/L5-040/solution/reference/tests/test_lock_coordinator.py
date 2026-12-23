import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from lock_coordinator.engine import ValidationError, run_scenario


class LockCoordinatorTests(unittest.TestCase):
    def test_no_contention(self):
        report = run_scenario(
            {
                "tasks": [
                    {"task_id": "short", "priority": 1, "max_retries": 0, "locks": ["r1"]},
                    {"task_id": "long", "priority": 2, "max_retries": 0, "locks": ["r2", "r3"]},
                ]
            }
        )
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["rounds"], 2)
        self.assertEqual(report["metrics"]["deadlocks_detected"], 0)
        by_id = {task["task_id"]: task for task in report["tasks"]}
        self.assertEqual(by_id["short"]["completed_round"], 1)
        self.assertEqual(by_id["long"]["completed_round"], 2)

    def test_same_resource_priority_order(self):
        report = run_scenario(
            {
                "tasks": [
                    {"task_id": "low", "priority": 5, "max_retries": 0, "locks": ["r"]},
                    {"task_id": "high", "priority": 1, "max_retries": 0, "locks": ["r"]},
                ]
            }
        )
        by_id = {task["task_id"]: task for task in report["tasks"]}
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["rounds"], 2)
        self.assertEqual(by_id["high"]["completed_round"], 1)
        self.assertEqual(by_id["low"]["completed_round"], 2)
        self.assertEqual(by_id["high"]["attempts"], 1)
        self.assertEqual(by_id["low"]["attempts"], 1)
        self.assertEqual(report["metrics"]["deadlocks_detected"], 0)

    def test_deadlock_retry(self):
        report = run_scenario(
            {
                "tasks": [
                    {"task_id": "A", "priority": 2, "max_retries": 1, "locks": ["r1", "r2"]},
                    {"task_id": "B", "priority": 1, "max_retries": 1, "locks": ["r2", "r1"]},
                ]
            }
        )
        by_id = {task["task_id"]: task for task in report["tasks"]}
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["metrics"]["deadlocks_detected"], 1)
        self.assertEqual(report["metrics"]["retries"], 1)
        self.assertEqual(report["deadlocks"][0]["victim"], "A")
        self.assertEqual(report["deadlocks"][0]["action"], "retry")
        self.assertEqual(by_id["A"]["attempts"], 2)
        self.assertEqual(by_id["A"]["retries"], 1)
        self.assertEqual(by_id["B"]["attempts"], 1)

    def test_deadlock_retry_exhausted(self):
        report = run_scenario(
            {
                "tasks": [
                    {"task_id": "A", "priority": 2, "max_retries": 0, "locks": ["r1", "r2"]},
                    {"task_id": "B", "priority": 1, "max_retries": 0, "locks": ["r2", "r1"]},
                ]
            }
        )
        by_id = {task["task_id"]: task for task in report["tasks"]}
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["deadlocks"][0]["victim"], "A")
        self.assertEqual(report["deadlocks"][0]["action"], "failed")
        self.assertEqual(by_id["A"]["status"], "failed")
        self.assertEqual(by_id["A"]["failed_reason"], "deadlock_retry_exhausted")
        self.assertEqual(by_id["B"]["status"], "completed")
        self.assertEqual(report["metrics"]["aborts"], 1)
        self.assertEqual(report["metrics"]["deadlocks_detected"], 1)

    def test_timeout_and_invalid_input(self):
        report = run_scenario(
            {
                "max_rounds": 1,
                "tasks": [
                    {"task_id": "A", "priority": 1, "max_retries": 0, "locks": ["r1", "r2"]}
                ],
            }
        )
        self.assertEqual(report["status"], "timeout")
        self.assertEqual(report["rounds"], 1)
        self.assertEqual(report["tasks"][0]["status"], "pending")
        self.assertEqual(report["metrics"]["pending"], 1)

        with self.assertRaises(ValidationError):
            run_scenario({"tasks": [{"task_id": "", "priority": 1, "max_retries": 0, "locks": ["r"]}]})
        with self.assertRaises(ValidationError):
            run_scenario({"max_rounds": 0, "tasks": [{"task_id": "A", "priority": 1, "max_retries": 0, "locks": ["r"]}]})

    def test_cli_is_deterministic(self):
        root = Path(__file__).resolve().parent.parent
        scenario = {
            "max_rounds": 3,
            "tasks": [
                {"task_id": "A", "priority": 2, "max_retries": 1, "locks": ["r1", "r2"]},
                {"task_id": "B", "priority": 1, "max_retries": 1, "locks": ["r2", "r1"]},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            scenario_path = tmp_path / "scenario.json"
            scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
            out1 = tmp_path / "one.json"
            out2 = tmp_path / "two.json"

            for output in (out1, out2):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "lock_coordinator",
                        "run",
                        "--scenario",
                        str(scenario_path),
                        "--out",
                        str(output),
                    ],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

            self.assertEqual(
                out1.read_text(encoding="utf-8"),
                out2.read_text(encoding="utf-8"),
            )

            invalid_path = tmp_path / "invalid.json"
            invalid_path.write_text(
                json.dumps({"tasks": [{"task_id": "A", "priority": 1, "max_retries": 0, "locks": []}]}),
                encoding="utf-8",
            )
            invalid_result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "lock_coordinator",
                    "run",
                    "--scenario",
                    str(invalid_path),
                    "--out",
                    str(tmp_path / "bad.json"),
                ],
                cwd=str(root),
                capture_output=True,
                text=True,
            )
            self.assertEqual(invalid_result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
