import unittest

from perfgate.gate import evaluate_case


def policy():
    return {
        "version": "v3",
        "threshold_pct": 12.0,
        "aggregate": "first_run",
        "direction_aware": False,
        "cost_weights": {"false_positive": 3.0, "false_negative": 4.0},
    }


def case(case_id, runs, direction="higher_is_worse", mean=100.0, stdev=1.0):
    return {
        "case_id": case_id,
        "benchmark": "search_p95_ms",
        "metric": "p95_ms",
        "direction": direction,
        "timestamp": "2026-05-01T02:00:00Z",
        "commit": "deadbee",
        "branch": "main",
        "policy_version": "v3",
        "baseline": {"mean": mean, "stdev": stdev},
        "current_runs": runs,
        "repeat_count": len(runs),
    }


class RecalibrationRegressionTests(unittest.TestCase):
    def test_noisy_first_run_outlier_does_not_block(self):
        item = case(
            "reg-outlier",
            [128.0, 99.0, 101.0, 100.0, 102.0],
            mean=100.0,
            stdev=8.0,
        )
        result = evaluate_case(item, policy())
        self.assertEqual(result["decision"], "pass")
        self.assertIn("median", result["reason"])
        self.assertIn("within", result["reason"])
        # Observed value must be the robust aggregate (median 101.0), not the first run.
        self.assertAlmostEqual(result["observed_value"], 101.0, places=3)
        self.assertLess(result["delta_pct"], 5.0)

    def test_stable_sub_threshold_regression_blocks(self):
        item = case(
            "reg-stable-small",
            [108.0, 107.5, 108.5, 107.0, 108.2],
            mean=100.0,
            stdev=1.0,
        )
        result = evaluate_case(item, policy())
        self.assertEqual(result["decision"], "block")
        self.assertIn("median", result["reason"])
        self.assertIn("exceeded", result["reason"])
        self.assertGreater(result["delta_pct"], 6.0)
        self.assertLess(result["delta_pct"], 12.0)
        self.assertLess(result["threshold_pct"], result["delta_pct"])

    def test_lower_is_worse_throughput_regression_blocks(self):
        item = case(
            "reg-throughput",
            [860.0, 855.0, 865.0, 858.0, 862.0],
            direction="lower_is_worse",
            mean=1000.0,
            stdev=8.0,
        )
        result = evaluate_case(item, policy())
        self.assertEqual(result["decision"], "block")
        self.assertIn("lower_is_worse", result["reason"])
        self.assertGreater(result["delta_pct"], 10.0)

    def test_high_noise_stable_regression_still_blocks(self):
        item = case(
            "reg-noisy-large",
            [124.0, 127.0, 122.0, 126.0, 125.0],
            mean=100.0,
            stdev=3.0,
        )
        result = evaluate_case(item, policy())
        self.assertEqual(result["decision"], "block")
        self.assertIn("adaptive bound", result["reason"])

    def test_decision_reason_contains_numeric_evidence(self):
        item = case(
            "reg-reason",
            [108.0, 107.5, 108.5, 107.0, 108.2],
            mean=100.0,
            stdev=1.0,
        )
        result = evaluate_case(item, policy())
        self.assertIn("%", result["reason"])
        self.assertIn("noise", result["reason"])
        self.assertIn(f"{result['delta_pct']:.2f}%", result["reason"])


if __name__ == "__main__":
    unittest.main()
