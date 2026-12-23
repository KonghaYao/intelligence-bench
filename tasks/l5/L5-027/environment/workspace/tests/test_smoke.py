from gateway import Router, create_server


def test_import_and_output_structure():
    assert callable(create_server)
    models = [
        {
            "id": "m1",
            "upstream": "mock",
            "region": "us",
            "context_window": 1000,
            "modalities": ["text"],
            "supports_tools": False,
            "input_cost_cents_per_1k": 10,
            "output_cost_cents_per_1k": 10,
            "latency_ms": 50,
            "quality_tier": 3,
            "rpm_limit": 10,
            "health": "healthy",
        }
    ]
    quotas = {"tenants": {"t1": {"budget_cents": 100, "rpm_limit": 10}}}
    router = Router(
        models,
        quotas,
        upstream=lambda model_id, request: {
            "ok": True,
            "output": "ok",
            "error": None,
        },
    )
    result = router.route(
        {
            "request_id": "r1",
            "tenant": "t1",
            "input_tokens": 100,
            "output_tokens": 0,
            "modality": "text",
            "requires_tools": False,
            "policy": "cost",
        },
        now_ms=0,
    )
    assert result["status"] == "ok"
    assert set(result) == {
        "request_id",
        "status",
        "model_id",
        "region",
        "estimated_cost_cents",
        "fallback_used",
        "attempts",
    }
