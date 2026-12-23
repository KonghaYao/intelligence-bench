import copy
import unittest

from docflow import execute_workflow


def make_provider(
    provider_id,
    capabilities,
    *,
    languages=None,
    concurrency=1,
    cost=1,
    quota=100,
    quality=0.5,
    speed=1,
    retries=0,
    fallback=None,
    online=True,
    simulate_fail_count=0,
):
    return {
        "id": provider_id,
        "capabilities": list(capabilities),
        "languages": list(languages) if languages is not None else ["any"],
        "concurrency": concurrency,
        "cost_cents_per_page": cost,
        "quota_pages": quota,
        "quality_score": quality,
        "speed_pages_per_min": speed,
        "retries": retries,
        "fallback": list(fallback) if fallback is not None else [],
        "online": online,
        "simulate_fail_count": simulate_fail_count,
    }


def make_workflow(
    steps,
    *,
    documents=None,
    max_parallel=2,
    budget=1000,
):
    if documents is None:
        documents = [{"id": "d1", "pages": 1, "language": "en"}]
    return {
        "max_parallel": max_parallel,
        "budget_cents": budget,
        "documents": documents,
        "steps": steps,
    }


def success_runner(provider_id, request):
    return {
        "ok": True,
        "output_key": f"{provider_id}:{request['step_id']}",
        "error": None,
    }


class WorkflowTests(unittest.TestCase):
    def test_dependencies_concurrency_and_peak(self):
        providers = [
            make_provider(
                "p1",
                ["ocr", "translate"],
                concurrency=2,
                cost=1,
                speed=1,
            )
        ]
        workflow = make_workflow(
            [
                {
                    "id": "s1",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 1,
                    "depends_on": [],
                },
                {
                    "id": "s2",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 2,
                    "depends_on": [],
                },
                {
                    "id": "s3",
                    "document": "d1",
                    "capability": "translate",
                    "priority": 0,
                    "depends_on": ["s1"],
                },
            ],
            max_parallel=2,
        )

        report = execute_workflow(workflow, providers, runner=success_runner)
        by_id = {step["step_id"]: step for step in report["steps"]}

        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["peak_parallel"], 2)
        self.assertEqual(by_id["s1"]["start_minute"], 0)
        self.assertEqual(by_id["s1"]["end_minute"], 1)
        self.assertEqual(by_id["s2"]["start_minute"], 0)
        self.assertGreaterEqual(
            by_id["s3"]["start_minute"], by_id["s1"]["end_minute"]
        )

    def test_provider_concurrency_limit(self):
        providers = [
            make_provider("p1", ["ocr"], concurrency=1, speed=1)
        ]
        workflow = make_workflow(
            [
                {
                    "id": "s1",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 1,
                    "depends_on": [],
                },
                {
                    "id": "s2",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 2,
                    "depends_on": [],
                },
            ],
            max_parallel=2,
        )

        report = execute_workflow(workflow, providers, runner=success_runner)
        by_id = {step["step_id"]: step for step in report["steps"]}

        self.assertEqual(report["peak_parallel"], 1)
        self.assertEqual(by_id["s1"]["start_minute"], 0)
        self.assertEqual(by_id["s2"]["start_minute"], 1)

    def test_budget_only_counts_success_and_becomes_exhausted(self):
        providers = [make_provider("p1", ["ocr"], cost=1, quota=100)]
        workflow = make_workflow(
            [
                {
                    "id": "s1",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 1,
                    "depends_on": [],
                },
                {
                    "id": "s2",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 2,
                    "depends_on": [],
                },
            ],
            max_parallel=1,
            budget=1,
        )

        report = execute_workflow(workflow, providers, runner=success_runner)
        reasons = {item["step_id"]: item["reason"] for item in report["unassigned"]}

        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["total_cost_cents"], 1)
        self.assertEqual(reasons["s2"], "budget_exhausted")

    def test_retry_then_fallback_order(self):
        providers = [
            make_provider(
                "bad",
                ["translate"],
                cost=1,
                quality=0.9,
                retries=1,
                fallback=["good"],
            ),
            make_provider(
                "good",
                ["translate"],
                cost=2,
                quality=0.5,
                retries=0,
            ),
        ]
        workflow = make_workflow(
            [
                {
                    "id": "s1",
                    "document": "d1",
                    "capability": "translate",
                    "priority": 1,
                    "depends_on": [],
                }
            ],
            max_parallel=1,
        )

        calls = []

        def runner(provider_id, request):
            calls.append((provider_id, request["step_id"]))
            if provider_id == "bad":
                return {"ok": False, "output_key": None, "error": "boom"}
            return {
                "ok": True,
                "output_key": f"{provider_id}:{request['step_id']}",
                "error": None,
            }

        report = execute_workflow(workflow, providers, runner=runner)
        step = report["steps"][0]

        self.assertEqual(calls, [("bad", "s1"), ("bad", "s1"), ("good", "s1")])
        self.assertEqual(step["status"], "success")
        self.assertEqual(step["provider_id"], "good")
        self.assertEqual(step["output_key"], "good:s1")
        self.assertEqual(
            [attempt["provider_id"] for attempt in step["attempts"]],
            ["bad", "bad", "good"],
        )

    def test_failure_quota_and_dependency_failed_reasons(self):
        providers = [
            make_provider("p1", ["ocr"], quota=1, retries=0, fallback=[])
        ]
        workflow = make_workflow(
            [
                {
                    "id": "s1",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 1,
                    "depends_on": [],
                },
                {
                    "id": "s2",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 2,
                    "depends_on": ["s1"],
                },
            ],
            max_parallel=1,
        )

        def failing_runner(provider_id, request):
            return {"ok": False, "output_key": None, "error": "failed"}

        report = execute_workflow(workflow, providers, runner=failing_runner)
        by_id = {item["step_id"]: item for item in report["unassigned"]}

        self.assertEqual(report["steps"][0]["status"], "failed")
        self.assertEqual(by_id["s1"]["reason"], "all_providers_failed")
        self.assertEqual(report["steps"][1]["status"], "skipped")
        self.assertEqual(by_id["s2"]["reason"], "dependency_failed")

    def test_no_capable_quota_and_cycle_reasons(self):
        providers = [make_provider("p1", ["ocr"], quota=1)]
        workflow = make_workflow(
            [
                {
                    "id": "c1",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 1,
                    "depends_on": ["c2"],
                },
                {
                    "id": "c2",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 2,
                    "depends_on": ["c1"],
                },
                {
                    "id": "nocap",
                    "document": "d1",
                    "capability": "translate",
                    "priority": 3,
                    "depends_on": [],
                },
                {
                    "id": "s1",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 4,
                    "depends_on": [],
                },
                {
                    "id": "s2",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 5,
                    "depends_on": [],
                },
            ],
            max_parallel=1,
        )

        report = execute_workflow(workflow, providers, runner=success_runner)
        by_id = {item["step_id"]: item for item in report["unassigned"]}

        self.assertEqual(by_id["c1"]["reason"], "dependency_cycle")
        self.assertEqual(by_id["c2"]["reason"], "dependency_cycle")
        self.assertEqual(by_id["nocap"]["reason"], "no_capable_provider")
        self.assertEqual(by_id["s2"]["reason"], "quota_exhausted")

    def test_inputs_not_modified_and_runs_deterministic(self):
        providers = [make_provider("p1", ["ocr"], concurrency=2)]
        workflow = make_workflow(
            [
                {
                    "id": "s1",
                    "document": "d1",
                    "capability": "ocr",
                    "priority": 1,
                    "depends_on": [],
                }
            ]
        )
        workflow_before = copy.deepcopy(workflow)
        providers_before = copy.deepcopy(providers)

        first = execute_workflow(workflow, providers, runner=success_runner)
        second = execute_workflow(workflow, providers, runner=success_runner)

        self.assertEqual(workflow, workflow_before)
        self.assertEqual(providers, providers_before)
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
