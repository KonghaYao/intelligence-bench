from docflow import execute_workflow


def test_import_and_output_structure():
    workflow = {
        "max_parallel": 1,
        "budget_cents": 10,
        "documents": [{"id": "d1", "pages": 1, "language": "en"}],
        "steps": [
            {
                "id": "s1",
                "document": "d1",
                "capability": "translate",
                "priority": 1,
                "depends_on": [],
            }
        ],
    }
    providers = [
        {
            "id": "p1",
            "capabilities": ["translate"],
            "languages": ["any"],
            "concurrency": 1,
            "cost_cents_per_page": 1,
            "quota_pages": 5,
            "quality_score": 0.9,
            "speed_pages_per_min": 1,
            "retries": 0,
            "fallback": [],
            "online": True,
            "simulate_fail_count": 0,
        }
    ]

    def runner(provider_id, request):
        return {
            "ok": True,
            "output_key": "%s:%s" % (provider_id, request["step_id"]),
            "error": None,
        }

    result = execute_workflow(workflow, providers, runner=runner)
    assert set(result) == {
        "status",
        "steps",
        "unassigned",
        "total_cost_cents",
        "peak_parallel",
    }
