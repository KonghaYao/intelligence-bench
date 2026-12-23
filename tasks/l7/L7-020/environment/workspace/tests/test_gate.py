import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from perfgate.gate import evaluate_case, evaluate_cases
from perfgate.io_utils import load_cases, load_policy

ROOT = Path(__file__).resolve().parent.parent


def base_policy():
    return {
        "version": "v3",
        "threshold_pct": 12.0,
        "aggregate": "first_run",
        "direction_aware": False,
        "cost_weights": {"false_positive": 3.0, "false_negative": 4.0},
    }


def make_case(case_id="case-1", runs=None, mean=100.0, stdev=1.0, direction="higher_is_worse"):
    return {
        "case_id": case_id,
        "benchmark": "search_p95_ms",
        "metric": "p95_ms",
        "direction": direction,
        "timestamp": "2026-01-10T02:00:00Z",
        "commit": "abc1234",
        "branch": "main",
        "policy_version": "v3",
        "baseline": {"mean": mean, "stdev": stdev},
        "current_runs": runs if runs is not None else [100.5, 99.8, 100.2, 101.0, 99.6],
        "repeat_count": 5,
    }


class GateBaselineTests(unittest.TestCase):
    def test_obvious_regression_blocked(self):
        case = make_case(runs=[145.0, 143.0, 146.0, 144.0, 145.5])
        result = evaluate_case(case, base_policy())
        self.assertEqual(result["decision"], "block")
        self.assertGreater(result["delta_pct"], 30.0)
        self.assertTrue(result["reason"])
        self.assertIn("exceeded", result["reason"])

    def test_stable_within_threshold_passes(self):
        case = make_case(runs=[101.5, 100.8, 100.2, 101.0, 100.6])
        result = evaluate_case(case, base_policy())
        self.assertEqual(result["decision"], "pass")
        self.assertLess(result["delta_pct"], 5.0)
        self.assertTrue(result["reason"])

    def test_output_fields_contract(self):
        case = make_case()
        result = evaluate_case(case, base_policy())
        required = {
            "case_id", "benchmark", "decision", "reason", "baseline_value",
            "observed_value", "delta_pct", "threshold_pct", "policy_version",
        }
        self.assertTrue(required.issubset(result.keys()))
        self.assertEqual(result["case_id"], "case-1")
        self.assertEqual(result["benchmark"], "search_p95_ms")
        self.assertIn(result["decision"], ("block", "pass"))
        self.assertIsInstance(result["baseline_value"], float)
        self.assertIsInstance(result["observed_value"], float)
        self.assertIsInstance(result["delta_pct"], float)
        self.assertIsInstance(result["threshold_pct"], float)
        self.assertEqual(result["policy_version"], "v3")

    def test_evaluate_cases_summary(self):
        cases = [
            make_case("c-block", runs=[150.0, 149.0, 151.0, 150.0, 148.0]),
            make_case("c-pass", runs=[100.5, 100.0, 100.2, 99.9, 100.1]),
        ]
        report = evaluate_cases(cases, base_policy())
        self.assertEqual(report["summary"], {"total": 2, "blocked": 1, "passed": 1})
        self.assertEqual(len(report["cases"]), 2)
        self.assertEqual(report["policy_version"], "v3")

    def test_validation_rejects_bad_case(self):
        case = make_case()
        case["current_runs"] = []
        with self.assertRaises(ValueError):
            evaluate_case(case, base_policy())

    def test_load_policy_and_cases_directory(self):
        policy = load_policy(ROOT / "policy.json")
        self.assertEqual(policy["version"], "v3")
        self.assertIn("cost_weights", policy)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "b.jsonl").write_text(json.dumps(make_case("c2")) + "\n", encoding="utf-8")
            (tmp / "a.jsonl").write_text(json.dumps(make_case("c1")) + "\n", encoding="utf-8")
            rows = load_cases(tmp)
            self.assertEqual([r["case_id"] for r in rows], ["c1", "c2"])

    def test_cli_exit_codes_and_json(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            healthy = tmp / "healthy.jsonl"
            regression = tmp / "regression.jsonl"
            healthy.write_text(json.dumps(make_case("ok")) + "\n", encoding="utf-8")
            regression.write_text(
                json.dumps(make_case("bad", runs=[155.0, 154.0, 156.0, 153.0, 155.0])) + "\n",
                encoding="utf-8",
            )
            policy_path = ROOT / "policy.json"
            proc = subprocess.run(
                [sys.executable, "-m", "perfgate", "gate", "--results", str(healthy),
                 "--policy", str(policy_path), "--format", "json"],
                cwd=str(ROOT), capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertIn("cases", payload)
            self.assertIn("summary", payload)
            self.assertEqual(payload["cases"][0]["decision"], "pass")

            proc = subprocess.run(
                [sys.executable, "-m", "perfgate", "gate", "--results", str(regression),
                 "--policy", str(policy_path), "--format", "json"],
                cwd=str(ROOT), capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["cases"][0]["decision"], "block")
            self.assertEqual(payload["summary"]["blocked"], 1)

            proc = subprocess.run(
                [sys.executable, "-m", "perfgate", "gate", "--results", str(tmp / "missing.jsonl"),
                 "--policy", str(policy_path)],
                cwd=str(ROOT), capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 2)

            proc = subprocess.run(
                [sys.executable, "-m", "perfgate", "gate", "--results", str(healthy),
                 "--policy", str(policy_path), "--format", "text"],
                cwd=str(ROOT), capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("policy=v3", proc.stdout)


if __name__ == "__main__":
    unittest.main()
