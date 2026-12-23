import unittest

from review_coordinator import coordinate


def make_case(reviewers, tasks):
    return {
        "change": {
            "id": "change-1",
            "base_revision": "rev-1",
            "files": ["a.py"],
        },
        "reviewers": reviewers,
        "tasks": tasks,
    }


def make_task(task_id="t1", file_name="a.py", role="review", priority=1):
    return {
        "id": task_id,
        "file": file_name,
        "required_role": role,
        "priority": priority,
    }


class ReviewCoordinatorTests(unittest.TestCase):
    def test_duplicate_findings_are_merged(self):
        reviewers = [
            {"id": "a", "roles": ["review"]},
            {"id": "b", "roles": ["review"]},
        ]
        tasks = [make_task("t1"), make_task("t2")]

        def dispatch(task, reviewer_id):
            return {
                "status": "ok",
                "revision": "rev-1",
                "findings": [
                    {
                        "rule": "R1",
                        "line": 10,
                        "severity": "block",
                        "evidence": "same",
                    }
                ],
            }

        report = coordinate(make_case(reviewers, tasks), dispatch)

        self.assertEqual(len(report["dispatches"]), 2)
        self.assertEqual(len(report["merged_findings"]), 1)
        self.assertEqual(
            report["merged_findings"][0]["supporters"],
            ["a", "b"],
        )
        self.assertEqual(report["gate_status"], "changes_requested")

    def test_failed_first_dispatch_is_retried_with_other_reviewer(self):
        reviewers = [
            {"id": "a", "roles": ["review"]},
            {"id": "b", "roles": ["review"]},
        ]
        tasks = [make_task("t1")]
        calls = []

        def dispatch(task, reviewer_id):
            calls.append(reviewer_id)
            if len(calls) == 1:
                return {"status": "failed", "error": "boom"}
            return {
                "status": "ok",
                "revision": "rev-1",
                "findings": [
                    {
                        "rule": "R2",
                        "line": 3,
                        "severity": "warn",
                        "evidence": "ok",
                    }
                ],
            }

        report = coordinate(make_case(reviewers, tasks), dispatch)

        self.assertEqual(calls, ["a", "b"])
        self.assertEqual(len(report["dispatches"]), 2)
        self.assertEqual(report["unresolved_tasks"], [])
        self.assertEqual(len(report["merged_findings"]), 1)
        self.assertEqual(report["gate_status"], "approved")

    def test_stale_results_trigger_retry_and_then_unresolved(self):
        reviewers = [
            {"id": "a", "roles": ["review"]},
            {"id": "b", "roles": ["review"]},
        ]
        tasks = [make_task("t1")]

        def dispatch(task, reviewer_id):
            return {
                "status": "ok",
                "revision": "old-revision",
                "findings": [
                    {
                        "rule": "R3",
                        "line": 1,
                        "severity": "block",
                        "evidence": "stale",
                    }
                ],
            }

        report = coordinate(make_case(reviewers, tasks), dispatch)

        self.assertEqual(len(report["dispatches"]), 2)
        self.assertEqual(len(report["stale_results"]), 2)
        self.assertEqual(report["merged_findings"], [])
        self.assertEqual(report["unresolved_tasks"], ["t1"])
        self.assertEqual(report["gate_status"], "blocked")

    def test_conflict_is_resolved_by_independent_reviewer(self):
        reviewers = [
            {"id": "a", "roles": ["review"]},
            {"id": "b", "roles": ["review"]},
            {"id": "c", "roles": ["review"]},
        ]
        tasks = [make_task("t1"), make_task("t2")]
        tie_calls = []

        def dispatch(task, reviewer_id):
            if task["id"].startswith("tie:"):
                tie_calls.append((task["id"], reviewer_id))
                return {
                    "status": "ok",
                    "revision": "rev-1",
                    "findings": [
                        {
                            "rule": "R1",
                            "line": 10,
                            "severity": "block",
                            "evidence": "tie-evidence",
                        }
                    ],
                }

            if reviewer_id == "a":
                return {
                    "status": "ok",
                    "revision": "rev-1",
                    "findings": [
                        {
                            "rule": "R1",
                            "line": 10,
                            "severity": "block",
                            "evidence": "e1",
                        }
                    ],
                }
            return {
                "status": "ok",
                "revision": "rev-1",
                "findings": [
                    {
                        "rule": "R1",
                        "line": 10,
                        "severity": "warn",
                        "evidence": "e2",
                    }
                ],
            }

        report = coordinate(make_case(reviewers, tasks), dispatch)

        self.assertEqual(len(tie_calls), 1)
        self.assertEqual(tie_calls[0][1], "c")
        self.assertEqual(len(report["conflicts"]), 1)
        self.assertEqual(report["conflicts"][0]["resolved_by"], "c")
        self.assertEqual(report["conflicts"][0]["winner"], "block")
        self.assertEqual(report["unresolved_conflicts"], [])
        self.assertEqual(report["gate_status"], "changes_requested")

    def test_conflict_without_independent_reviewer_is_unresolved(self):
        reviewers = [
            {"id": "a", "roles": ["review"]},
            {"id": "b", "roles": ["review"]},
        ]
        tasks = [make_task("t1"), make_task("t2")]

        def dispatch(task, reviewer_id):
            severity = "block" if reviewer_id == "a" else "warn"
            return {
                "status": "ok",
                "revision": "rev-1",
                "findings": [
                    {
                        "rule": "R1",
                        "line": 10,
                        "severity": severity,
                        "evidence": "e",
                    }
                ],
            }

        report = coordinate(make_case(reviewers, tasks), dispatch)

        self.assertEqual(len(report["dispatches"]), 2)
        self.assertEqual(len(report["unresolved_conflicts"]), 1)
        self.assertEqual(report["gate_status"], "blocked")

    def test_invalid_findings_are_ignored_and_recorded(self):
        reviewers = [{"id": "a", "roles": ["review"]}]
        tasks = [make_task("t1")]

        def dispatch(task, reviewer_id):
            self.assertIn("review", ["review"])
            return {
                "status": "ok",
                "revision": "rev-1",
                "findings": [
                    {"line": 1, "severity": "block", "evidence": "missing-rule"},
                    {
                        "rule": "R1",
                        "line": 0,
                        "severity": "block",
                        "evidence": "bad-line",
                    },
                    {
                        "rule": "R1",
                        "line": 1,
                        "severity": "critical",
                        "evidence": "bad-severity",
                    },
                    {
                        "rule": "R1",
                        "line": 2,
                        "severity": "info",
                        "evidence": "valid",
                    },
                ],
            }

        report = coordinate(make_case(reviewers, tasks), dispatch)

        self.assertEqual(len(report["invalid_findings"]), 3)
        self.assertEqual(len(report["merged_findings"]), 1)
        self.assertEqual(report["merged_findings"][0]["severity"], "info")
        self.assertEqual(report["gate_status"], "approved")


if __name__ == "__main__":
    unittest.main()
