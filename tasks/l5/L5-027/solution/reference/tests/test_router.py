import http.client
import json
import threading

import pytest

from gateway import Router, create_server


class FakeUpstream:
    def __init__(self, results=None, default=None):
        self.results = results or {}
        self.calls = []
        if default is None:
            default = {"ok": True, "output": "ok", "error": None}
        self.default = default

    def __call__(self, model_id, request):
        self.calls.append((model_id, request))
        result = self.results.get(model_id, self.default)
        if callable(result):
            result = result(model_id, request)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, dict):
            return dict(result)
        return result


def make_model(model_id="m1", **overrides):
    model = {
        "id": model_id,
        "upstream": "mock",
        "region": "us",
        "context_window": 10000,
        "modalities": ["text"],
        "supports_tools": False,
        "input_cost_cents_per_1k": 100,
        "output_cost_cents_per_1k": 100,
        "latency_ms": 100,
        "quality_tier": 3,
        "rpm_limit": 100,
        "health": "healthy",
    }
    model.update(overrides)
    return model


def make_request(**overrides):
    request = {
        "request_id": "req-1",
        "tenant": "t",
        "input_tokens": 100,
        "output_tokens": 0,
        "modality": "text",
        "requires_tools": False,
        "policy": "cost",
    }
    request.update(overrides)
    return request


def make_quotas(**tenant_overrides):
    tenant = {"budget_cents": 100000, "rpm_limit": 100}
    tenant.update(tenant_overrides)
    return {"tenants": {"t": tenant}}


def make_router(
    models,
    quotas=None,
    upstream=None,
    clock=None,
):
    if quotas is None:
        quotas = make_quotas()
    if upstream is None:
        upstream = FakeUpstream()
    if clock is None:
        clock = lambda: 0
    return Router(models, quotas, upstream=upstream, clock=clock)


def test_hard_constraints_filter_all_candidates():
    base = {
        "context_window": 10000,
        "modalities": ["text"],
        "supports_tools": True,
        "input_cost_cents_per_1k": 100,
        "output_cost_cents_per_1k": 100,
        "latency_ms": 100,
        "quality_tier": 3,
        "rpm_limit": 100,
        "health": "healthy",
        "region": "us",
    }

    models = [
        make_model("down", health="down", **{k: v for k, v in base.items() if k != "health"}),
        make_model("ctx", context_window=149, **{k: v for k, v in base.items() if k != "context_window"}),
        make_model("modal", modalities=["image"], **{k: v for k, v in base.items() if k != "modalities"}),
        make_model("tools", supports_tools=False, **{k: v for k, v in base.items() if k != "supports_tools"}),
        make_model("region", region="eu", **{k: v for k, v in base.items() if k != "region"}),
        make_model("slow", latency_ms=300, **{k: v for k, v in base.items() if k != "latency_ms"}),
        make_model("expensive", input_cost_cents_per_1k=100000, **{k: v for k, v in base.items() if k != "input_cost_cents_per_1k"}),
    ]

    upstream = FakeUpstream()
    router = make_router(models, upstream=upstream)
    request = make_request(
        input_tokens=100,
        output_tokens=50,
        requires_tools=True,
        region="us",
        max_cost_cents=50,
        max_latency_ms=200,
    )

    result = router.route(request, now_ms=1000)

    assert result == {
        "request_id": "req-1",
        "status": "unavailable",
        "reason": "no_eligible_model",
    }
    assert upstream.calls == []


def test_model_rpm_limit_filters_candidate():
    upstream = FakeUpstream()
    router = make_router([make_model("m", rpm_limit=1)], upstream=upstream)
    request = make_request()

    assert router.route(request, now_ms=1000)["status"] == "ok"
    second = router.route(request, now_ms=1000)

    assert second["status"] == "unavailable"
    assert second["reason"] == "no_eligible_model"
    assert len(upstream.calls) == 1


@pytest.mark.parametrize(
    "policy,expected_model,expected_cost",
    [
        ("cost", "A", 10),
        ("latency", "B", 14),
        ("quality", "C", 18),
        ("balanced", "D", 12),
    ],
)
def test_routing_policies(policy, expected_model, expected_cost):
    models = [
        make_model("A", input_cost_cents_per_1k=10, output_cost_cents_per_1k=0, latency_ms=1000, quality_tier=1),
        make_model("B", input_cost_cents_per_1k=14, output_cost_cents_per_1k=0, latency_ms=100, quality_tier=3),
        make_model("C", input_cost_cents_per_1k=18, output_cost_cents_per_1k=0, latency_ms=500, quality_tier=5),
        make_model("D", input_cost_cents_per_1k=12, output_cost_cents_per_1k=0, latency_ms=300, quality_tier=4),
    ]
    upstream = FakeUpstream()
    router = make_router(models, upstream=upstream)
    request = make_request(
        input_tokens=1000,
        output_tokens=0,
        policy=policy,
    )

    result = router.route(request, now_ms=1000)

    assert result["status"] == "ok"
    assert result["model_id"] == expected_model
    assert result["estimated_cost_cents"] == expected_cost
    assert result["fallback_used"] is False


def test_cost_rounds_up():
    model = make_model(
        "ceil",
        input_cost_cents_per_1k=1001,
        output_cost_cents_per_1k=1001,
    )
    router = make_router([model])
    request = make_request(input_tokens=1, output_tokens=1)

    result = router.route(request, now_ms=1000)

    assert result["status"] == "ok"
    assert result["estimated_cost_cents"] == 3


def test_budget_exhaustion_is_rejected_without_calling_upstream():
    upstream = FakeUpstream()
    quotas = make_quotas(budget_cents=9, rpm_limit=100)
    router = make_router([make_model()], quotas=quotas, upstream=upstream)

    result = router.route(make_request(), now_ms=1000)

    assert result == {
        "request_id": "req-1",
        "status": "rejected",
        "reason": "tenant_budget_exhausted",
    }
    assert upstream.calls == []


def test_tenant_rpm_window_and_recovery():
    quotas = make_quotas(budget_cents=100000, rpm_limit=2)
    router = make_router([make_model(rpm_limit=100)], quotas=quotas)
    request = make_request()

    assert router.route(request, now_ms=1000)["status"] == "ok"
    assert router.route(request, now_ms=1000)["status"] == "ok"

    rejected = router.route(request, now_ms=1000)
    assert rejected["status"] == "rejected"
    assert rejected["reason"] == "quota_exceeded"

    recovered = router.route(request, now_ms=61000)
    assert recovered["status"] == "ok"


def test_failed_model_calls_count_toward_model_rpm():
    failure = {"ok": False, "output": None, "error": "boom"}
    upstream = FakeUpstream(default=failure)
    router = make_router(
        [make_model("m", rpm_limit=1)],
        upstream=upstream,
    )
    request = make_request()

    first = router.route(request, now_ms=500)
    second = router.route(request, now_ms=500)

    assert first["status"] == "unavailable"
    assert first["reason"] == "all_upstreams_failed"
    assert second["status"] == "unavailable"
    assert second["reason"] == "no_eligible_model"
    assert len(upstream.calls) == 1


def test_fallback_records_attempts():
    models = [
        make_model("a", input_cost_cents_per_1k=100),
        make_model("b", input_cost_cents_per_1k=200),
    ]
    upstream = FakeUpstream(
        results={
            "a": {"ok": False, "output": None, "error": "first failed"},
            "b": {"ok": True, "output": "ok", "error": None},
        }
    )
    router = make_router(models, upstream=upstream)

    result = router.route(make_request(policy="cost"), now_ms=1000)

    assert result["status"] == "ok"
    assert result["model_id"] == "b"
    assert result["fallback_used"] is True
    assert result["estimated_cost_cents"] == 20
    assert result["attempts"] == [
        {"model_id": "a", "ok": False, "error": "first failed"},
        {"model_id": "b", "ok": True, "error": None},
    ]
    assert [call[0] for call in upstream.calls] == ["a", "b"]


def test_circuit_opens_after_two_failures_and_recovers_at_expiry():
    failure = {"ok": False, "output": None, "error": "boom"}
    upstream = FakeUpstream(default=failure)
    router = make_router(
        [make_model("m", rpm_limit=100)],
        upstream=upstream,
    )
    request = make_request()

    assert router.route(request, now_ms=1000)["reason"] == "all_upstreams_failed"
    assert router.route(request, now_ms=1001)["reason"] == "all_upstreams_failed"
    assert len(upstream.calls) == 2

    skipped = router.route(request, now_ms=1002)
    assert skipped["status"] == "unavailable"
    assert skipped["reason"] == "no_eligible_model"
    assert len(upstream.calls) == 2

    retried = router.route(request, now_ms=61001)
    assert retried["status"] == "unavailable"
    assert retried["reason"] == "all_upstreams_failed"
    assert len(upstream.calls) == 3


def test_http_server_endpoints_and_status_codes():
    models = [make_model("m", rpm_limit=100)]
    quotas = {
        "tenants": {
            "ok": {"budget_cents": 10000, "rpm_limit": 100},
            "limited": {"budget_cents": 10000, "rpm_limit": 1},
            "noelig": {"budget_cents": 10000, "rpm_limit": 100},
        }
    }
    router = make_router(
        models,
        quotas=quotas,
        upstream=FakeUpstream(),
        clock=lambda: 0,
    )
    server = create_server(router)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    host, port = server.server_address[:2]

    def http_call(method, path, payload=None, raw=None):
        connection = http.client.HTTPConnection(host, port, timeout=5)
        headers = {}
        body = None
        if raw is not None:
            body = raw
            headers["Content-Type"] = "application/json"
        elif payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        response_body = response.read()
        status = response.status
        connection.close()
        parsed = json.loads(response_body.decode("utf-8")) if response_body else None
        return status, parsed

    try:
        status, body = http_call("GET", "/health")
        assert status == 200
        assert body == {"status": "ok"}

        status, body = http_call(
            "POST",
            "/v1/route",
            payload=make_request(request_id="ok-1", tenant="ok"),
        )
        assert status == 200
        assert body["status"] == "ok"
        assert body["model_id"] == "m"

        status, _ = http_call(
            "POST",
            "/v1/route",
            payload=make_request(request_id="limited-1", tenant="limited"),
        )
        assert status == 200
        status, body = http_call(
            "POST",
            "/v1/route",
            payload=make_request(request_id="limited-2", tenant="limited"),
        )
        assert status == 429
        assert body["status"] == "rejected"
        assert body["reason"] == "quota_exceeded"

        status, body = http_call(
            "POST",
            "/v1/route",
            payload=make_request(
                request_id="noelig-1",
                tenant="noelig",
                modality="image",
            ),
        )
        assert status == 503
        assert body["status"] == "unavailable"
        assert body["reason"] == "no_eligible_model"

        status, body = http_call(
            "POST",
            "/v1/route",
            raw=b'{"broken":',
        )
        assert status == 400
        assert body["status"] == "bad_request"
        assert body["reason"] == "invalid_json"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert not thread.is_alive()


@pytest.mark.parametrize(
    "bad_request",
    [
        make_request(policy="unknown"),
        make_request(input_tokens=-1),
        make_request(output_tokens=-5),
        make_request(tenant="missing"),
    ],
)
def test_invalid_requests_raise_value_error(bad_request):
    router = make_router([make_model()])

    with pytest.raises(ValueError):
        router.route(bad_request, now_ms=0)


def test_results_are_deterministic_with_id_tiebreak():
    models_a = [
        make_model("b"),
        make_model("a"),
    ]
    models_b = [
        make_model("a"),
        make_model("b"),
    ]

    router_a = make_router(models_a)
    router_b = make_router(models_b)
    request = make_request(policy="cost")

    result_a = router_a.route(request, now_ms=1000)
    result_b = router_b.route(request, now_ms=1000)

    assert result_a == result_b
    assert result_a["model_id"] == "a"
