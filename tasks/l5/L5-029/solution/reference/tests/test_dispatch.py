from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from annotation_dispatch import dispatch
from annotation_dispatch import cli


def make_policy(**overrides):
    value = {
        "budget_cents": 10000,
        "qa_budget_cents": 1000,
        "min_quality_score": 0.5,
        "fairness_max_share": 1.0,
        "qa_sample_rate": 0.0001,
        "qa_required_domains": [],
        "qa_min_per_batch": 0,
    }
    value.update(overrides)
    return value


def make_annotator(identifier="a1", **overrides):
    value = {
        "id": identifier,
        "languages": ["en"],
        "domains": ["d"],
        "quality_score": 0.9,
        "cost_cents_per_task": 10,
        "max_tasks": 10,
        "open_tasks": 0,
        "active": True,
    }
    value.update(overrides)
    return value


def make_reviewer(identifier="q1", **overrides):
    value = {
        "id": identifier,
        "languages": ["en"],
        "domains": ["*"],
        "quality_score": 0.9,
        "cost_cents_per_review": 3,
        "max_reviews": 10,
        "open_reviews": 0,
        "active": True,
    }
    value.update(overrides)
    return value


def make_task(identifier="t1", **overrides):
    value = {
        "id": identifier,
        "language": "en",
        "domain": "d",
        "priority": 1,
        "requires_qa": False,
    }
    value.update(overrides)
    return value


class DispatchTests(unittest.TestCase):
    def test_load_balance_quality_cost_order(self):
        annotators = [
            make_annotator(
                "a1", open_tasks=1, quality_score=0.90, cost_cents_per_task=10
            ),
            make_annotator(
                "a2", open_tasks=1, quality_score=0.95, cost_cents_per_task=50
            ),
            make_annotator(
                "a3", open_tasks=1, quality_score=0.95, cost_cents_per_task=20
            ),
        ]
        tasks = [make_task("t1"), make_task("t2"), make_task("t3")]

        result = dispatch(
            annotators,
            [],
            tasks,
            make_policy(
                budget_cents=1000,
                fairness_max_share=1.0,
                min_quality_score=0.5,
            ),
        )

        self.assertEqual(
            [item["annotator_id"] for item in result["assignments"]],
            ["a3", "a2", "a1"],
        )
        self.assertEqual(
            [item["cost_cents"] for item in result["assignments"]],
            [20, 50, 10],
        )
        self.assertEqual(result["summary"]["total_assignment_cost_cents"], 80)
        self.assertEqual(
            result["summary"]["annotator_counts"],
            {"a1": 1, "a2": 1, "a3": 1},
        )

    def test_qualification_failures_use_no_eligible_reason(self):
        annotators = [
            make_annotator("capacity", max_tasks=1, open_tasks=1),
            make_annotator("low", domains=["d2"], quality_score=0.3),
            make_annotator("wrong_lang", languages=["fr"]),
        ]
        tasks = [
            make_task("t1"),
            make_task("t2", domain="d2"),
        ]

        result = dispatch(
            annotators,
            [],
            tasks,
            make_policy(min_quality_score=0.8, budget_cents=1000),
        )

        self.assertEqual(result["assignments"], [])
        self.assertEqual(
            result["unassigned"],
            [
                {"task_id": "t1", "reason": "no_eligible_annotator"},
                {"task_id": "t2", "reason": "no_eligible_annotator"},
            ],
        )

    def test_annotation_budget_and_fairness_reasons(self):
        annotators = [
            make_annotator("a1", max_tasks=10, cost_cents_per_task=10)
        ]
        tasks = [make_task("t1"), make_task("t2")]

        budget_result = dispatch(
            annotators,
            [],
            tasks,
            make_policy(
                budget_cents=10,
                fairness_max_share=1.0,
            ),
        )
        self.assertEqual(len(budget_result["assignments"]), 1)
        self.assertEqual(
            budget_result["unassigned"],
            [{"task_id": "t2", "reason": "budget_exhausted"}],
        )
        self.assertEqual(
            budget_result["summary"]["total_assignment_cost_cents"], 10
        )

        fairness_result = dispatch(
            annotators,
            [],
            tasks,
            make_policy(
                budget_cents=100,
                fairness_max_share=0.5,
            ),
        )
        self.assertEqual(len(fairness_result["assignments"]), 1)
        self.assertEqual(
            fairness_result["unassigned"],
            [{"task_id": "t2", "reason": "fairness_limit"}],
        )
        self.assertEqual(
            fairness_result["summary"]["annotator_counts"],
            {"a1": 1},
        )

    def test_qa_triggers_by_requirement_domain_and_sampling(self):
        tasks = [
            make_task("t1"),
            make_task("t2", requires_qa=True),
            make_task("t3", domain="special"),
            make_task("t4"),
            make_task("t5"),
        ]
        reviewers = [make_reviewer("q1", max_reviews=20)]

        result = dispatch(
            [make_annotator(domains=["d", "special"], max_tasks=20)],
            reviewers,
            tasks,
            make_policy(
                budget_cents=1000,
                qa_budget_cents=100,
                fairness_max_share=1.0,
                qa_sample_rate=0.25,
                qa_required_domains=["special"],
                qa_min_per_batch=0,
            ),
        )

        required = [
            item["qa"]["required"] for item in result["assignments"]
        ]
        self.assertEqual(
            required, [False, True, True, True, False]
        )
        self.assertEqual(
            result["assignments"][0]["qa"]["status"],
            "not_required",
        )
        for index in (1, 2, 3):
            qa = result["assignments"][index]["qa"]
            self.assertEqual(qa["status"], "assigned")
            self.assertEqual(qa["reviewer_id"], "q1")
        self.assertEqual(result["summary"]["qa_counts"], {"q1": 3})
        self.assertEqual(result["summary"]["total_qa_cost_cents"], 9)
        self.assertEqual(result["summary"]["qa_assigned_count"], 3)

    def test_qa_minimum_supplement_uses_original_task_order(self):
        tasks = [
            make_task("t1", priority=2),
            make_task("t2", priority=1),
            make_task("t3", priority=2),
        ]

        result = dispatch(
            [make_annotator(max_tasks=10)],
            [make_reviewer("q1")],
            tasks,
            make_policy(
                budget_cents=1000,
                qa_budget_cents=100,
                fairness_max_share=1.0,
                qa_sample_rate=0.01,
                qa_required_domains=[],
                qa_min_per_batch=2,
            ),
        )

        self.assertEqual(
            [item["task_id"] for item in result["assignments"]],
            ["t2", "t1", "t3"],
        )
        required_by_task = {
            item["task_id"]: item["qa"]["required"]
            for item in result["assignments"]
        }
        self.assertTrue(required_by_task["t1"])
        self.assertTrue(required_by_task["t2"])
        self.assertFalse(required_by_task["t3"])

    def test_qa_unavailable_zero_reviewer_and_budget_exhaustion(self):
        task = make_task("t1", requires_qa=True)
        annotators = [make_annotator()]

        ineligible_reviewers = [
            make_reviewer("inactive", active=False),
            make_reviewer("wrong_lang", languages=["fr"]),
            make_reviewer("wrong_domain", domains=["other"]),
            make_reviewer("low_quality", quality_score=0.3),
            make_reviewer("at_capacity", max_reviews=1, open_reviews=1),
        ]
        no_reviewer_result = dispatch(
            annotators,
            ineligible_reviewers,
            [task],
            make_policy(
                min_quality_score=0.5,
                qa_budget_cents=100,
                qa_sample_rate=0.0001,
            ),
        )
        no_reviewer_qa = no_reviewer_result["assignments"][0]["qa"]
        self.assertEqual(no_reviewer_qa["status"], "unavailable")
        self.assertEqual(no_reviewer_qa["reason"], "no_qa_reviewer")
        self.assertIsNone(no_reviewer_qa["reviewer_id"])

        budget_result = dispatch(
            annotators,
            [make_reviewer("q1", cost_cents_per_review=20)],
            [task],
            make_policy(
                qa_budget_cents=10,
                qa_sample_rate=0.0001,
            ),
        )
        budget_qa = budget_result["assignments"][0]["qa"]
        self.assertEqual(budget_qa["status"], "unavailable")
        self.assertEqual(budget_qa["reason"], "qa_budget_exhausted")
        self.assertIsNone(budget_qa["cost_cents"])

    def test_qa_success_updates_load_budget_and_summary(self):
        tasks = [
            make_task("t1", requires_qa=True),
            make_task("t2", requires_qa=True),
        ]
        reviewers = [
            make_reviewer(
                "q1",
                cost_cents_per_review=10,
                quality_score=0.9,
            ),
            make_reviewer(
                "q2",
                cost_cents_per_review=5,
                quality_score=0.7,
            ),
        ]

        result = dispatch(
            [make_annotator(max_tasks=10)],
            reviewers,
            tasks,
            make_policy(
                budget_cents=1000,
                qa_budget_cents=100,
                min_quality_score=0.5,
                fairness_max_share=1.0,
                qa_sample_rate=0.0001,
                qa_min_per_batch=0,
            ),
        )

        self.assertEqual(
            [
                item["qa"]["reviewer_id"]
                for item in result["assignments"]
            ],
            ["q2", "q1"],
        )
        self.assertEqual(
            result["summary"]["qa_counts"],
            {"q1": 1, "q2": 1},
        )
        self.assertEqual(result["summary"]["total_qa_cost_cents"], 15)
        self.assertEqual(result["summary"]["qa_assigned_count"], 2)

    def test_determinism_and_inputs_not_mutated(self):
        annotators = [make_annotator()]
        reviewers = [make_reviewer()]
        tasks = [make_task("t1", requires_qa=True)]
        policy = make_policy(qa_sample_rate=0.5)

        original = copy.deepcopy((annotators, reviewers, tasks, policy))
        first = dispatch(annotators, reviewers, tasks, policy)
        second = dispatch(annotators, reviewers, tasks, policy)

        self.assertEqual(first, second)
        self.assertEqual(
            (annotators, reviewers, tasks, policy),
            original,
        )

    def test_invalid_configuration_raises_value_error(self):
        valid_annotator = make_annotator()
        valid_reviewer = make_reviewer()
        valid_task = make_task()
        valid_policy = make_policy()

        cases = []

        policy_missing = copy.deepcopy(valid_policy)
        del policy_missing["budget_cents"]
        cases.append(
            ([valid_annotator], [valid_reviewer], [valid_task], policy_missing)
        )

        policy_zero_rate = copy.deepcopy(valid_policy)
        policy_zero_rate["qa_sample_rate"] = 0
        cases.append(
            ([valid_annotator], [valid_reviewer], [valid_task], policy_zero_rate)
        )

        policy_bad_share = copy.deepcopy(valid_policy)
        policy_bad_share["fairness_max_share"] = 1.1
        cases.append(
            ([valid_annotator], [valid_reviewer], [valid_task], policy_bad_share)
        )

        negative_cost = make_annotator(cost_cents_per_task=-1)
        cases.append(
            ([negative_cost], [valid_reviewer], [valid_task], valid_policy)
        )

        zero_capacity = make_annotator(max_tasks=0)
        cases.append(
            ([zero_capacity], [valid_reviewer], [valid_task], valid_policy)
        )

        bad_quality = make_annotator(quality_score=1.2)
        cases.append(
            ([bad_quality], [valid_reviewer], [valid_task], valid_policy)
        )

        bad_reviewer_capacity = make_reviewer(max_reviews=0)
        cases.append(
            ([valid_annotator], [bad_reviewer_capacity], [valid_task], valid_policy)
        )

        missing_task_field = copy.deepcopy(valid_task)
        del missing_task_field["domain"]
        cases.append(
            ([valid_annotator], [valid_reviewer], [missing_task_field], valid_policy)
        )

        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    dispatch(*case)

    def test_cli_success_and_invalid_configuration_exit_code(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            annotators_path = root / "annotators.json"
            reviewers_path = root / "reviewers.json"
            tasks_path = root / "tasks.json"
            policy_path = root / "policy.json"
            output_path = root / "plan.json"

            annotators_path.write_text(
                json.dumps([make_annotator()]), encoding="utf-8"
            )
            reviewers_path.write_text("[]", encoding="utf-8")
            tasks_path.write_text(
                json.dumps([make_task()]), encoding="utf-8"
            )
            policy_path.write_text(
                json.dumps(make_policy()), encoding="utf-8"
            )

            args = [
                "dispatch",
                "--annotators",
                str(annotators_path),
                "--qa-reviewers",
                str(reviewers_path),
                "--tasks",
                str(tasks_path),
                "--policy",
                str(policy_path),
                "--out",
                str(output_path),
            ]

            self.assertEqual(cli.main(args), 0)
            output = json.loads(output_path.read_text(encoding="utf-8"))
            self.assertIn("assignments", output)
            self.assertIn("unassigned", output)
            self.assertIn("summary", output)

            invalid_policy = make_policy(qa_sample_rate=0)
            policy_path.write_text(
                json.dumps(invalid_policy), encoding="utf-8"
            )
            self.assertEqual(cli.main(args), 2)


if __name__ == "__main__":
    unittest.main()
