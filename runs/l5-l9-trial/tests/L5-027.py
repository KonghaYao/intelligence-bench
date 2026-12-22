import copy
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.dont_write_bytecode = True

CHECKS = []
FAILURES = []
ROUTER_CLS = None
CREATE_SERVER = None
WORKSPACE = None


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:
        CHECKS.append({"name": name, "pass": False})
        detail = "%s: %s" % (type(exc).__name__, exc)
        if len(detail) > 1200:
            detail = detail[:1200] + "..."
        FAILURES.append("%s: %s" % (name, detail))


def emit_and_exit():
    passed = bool(CHECKS) and all(item["pass"] for item in CHECKS)
    payload = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    raise SystemExit(0 if passed else 1)


def base_model(model_id="m1", **overrides):
    model = {
        "id": model_id,
        "upstream": "mock",
        "region": "us",
        "context_window": 10000,
        "modalities": ["text"],
        "supports_tools": True,
        "input_cost_cents_per_1k": 100,
        "output_cost_cents_per_1k": 100,
        "latency_ms": 100,
        "quality_tier": 3,
        "rpm_limit": 100,
        "health": "healthy",
    }
    model.update(overrides)
    return model


def base_request(**overrides):
    request = {
        "request_id": "r1",
        "tenant": "t1",
        "input_tokens": 100,
        "output_tokens": 50,
        "modality": "text",
        "requires_tools": False,
        "policy": "cost",
    }
    request.update(overrides)
    return request


def default_quotas(**tenant_overrides):
    tenant = {"budget_cents": 1000000, "rpm_limit": 10000}
    tenant.update(tenant_overrides)
    return {"tenants": {"t1": tenant}}


class FixedClock:
    def __init__(self, value=1000):
        self.value = value

    def __call__(self):
        return self.value


def ok_upstream(model_id, request):
    return {"ok": True, "output": "ok-" + str(model_id), "error": None}


def make_router(models, quotas=None, upstream=None, clock=None):
    require(ROUTER_CLS is not None, "Router is unavailable")
    if quotas is None:
        quotas = default_quotas()
    if upstream is None:
        upstream = ok_upstream
    if clock is None:
        clock = FixedClock(1000)
    return ROUTER_CLS(
        copy.deepcopy(models),
        copy.deepcopy(quotas),
        upstream=upstream,
        clock=clock,
    )


def route_once(router, request, now_ms=1000):
    return router.route(copy.deepcopy(request), now_ms=now_ms)


def require_no_eligible(result, context=""):
    require(isinstance(result, dict), context + " result must be dict")
    require(result.get("status") == "unavailable",
            context + " expected status=unavailable, got %r" % (result,))
    require(result.get("reason") == "no_eligible_model",
            context + " expected reason=no_eligible_model, got %r" % (result,))


def require_ok(result, context=""):
    require(isinstance(result, dict), context + " result must be dict")
    require(result.get("status") == "ok",
            context + " expected status=ok, got %r" % (result,))
    require("attempts" in result and isinstance(result["attempts"], list),
            context + " missing attempts list")
    require("model_id" in result, context + " missing model_id")
    require("region" in result, context + " missing region")
    require("estimated_cost_cents" in result,
            context + " missing estimated_cost_cents")
    require("fallback_used" in result, context + " missing fallback_used")


def safe_get_json(data):
    try:
        return json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise AssertionError("response body is not valid JSON: %r (%s)" % (data, exc))


def http_call(port, method, path, body=None, headers=None, timeout=3.0):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        return response.status, data
    finally:
        conn.close()


def free_tcp_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def main():
    global ROUTER_CLS, CREATE_SERVER, WORKSPACE

    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_arguments", "pass": False})
        FAILURES.append("command_line_arguments: usage: python3 check.py <workspace_dir>")
        emit_and_exit()

    WORKSPACE = os.path.abspath(sys.argv[1])
    if not os.path.isdir(WORKSPACE):
        CHECKS.append({"name": "workspace_exists", "pass": False})
        FAILURES.append("workspace_exists: directory does not exist: %s" % WORKSPACE)
        emit_and_exit()

    sys.path.insert(0, WORKSPACE)

    def check_imports():
        global ROUTER_CLS, CREATE_SERVER
        import gateway
        require(hasattr(gateway, "Router"), "gateway must export Router")
        require(hasattr(gateway, "create_server"), "gateway must export create_server")
        require(callable(gateway.Router), "gateway.Router must be callable")
        require(callable(gateway.create_server), "gateway.create_server must be callable")
        ROUTER_CLS = gateway.Router
        CREATE_SERVER = gateway.create_server

    run_check("package_imports_and_exports", check_imports)

    def check_hard_constraints():
        require(ROUTER_CLS is not None, "Router unavailable")

        cases = [
            ("down", [base_model("m", health="down")], base_request()),
            ("context", [base_model("m", context_window=149)], base_request()),
            ("modality", [base_model("m", modalities=["image"])], base_request()),
            (
                "tools",
                [base_model("m", supports_tools=False)],
                base_request(requires_tools=True),
            ),
            (
                "region",
                [base_model("m", region="us")],
                base_request(region="eu"),
            ),
            (
                "max_cost",
                [base_model("m")],
                base_request(max_cost_cents=14),
            ),
            (
                "max_latency",
                [base_model("m", latency_ms=100)],
                base_request(max_latency_ms=99),
            ),
        ]

        for label, models, request in cases:
            router = make_router(models)
            result = route_once(router, request, now_ms=1000)
            require_no_eligible(result, label)

        # Model RPM limit: third condition requires count < rpm_limit.
        router = make_router([base_model("m", rpm_limit=1)])
        first = route_once(router, base_request(), now_ms=1000)
        require_ok(first, "model_rpm_seed")
        second = route_once(router, base_request(request_id="r2"), now_ms=1001)
        require_no_eligible(second, "model_rpm_limit")

        # Boundary-valid constraints should still be eligible.
        good_model = base_model(
            "m_ok",
            health="degraded",
            context_window=150,
            modalities=["text"],
            supports_tools=True,
            region="global",
            latency_ms=100,
        )
        good_req = base_request(
            region="eu",
            max_cost_cents=15,
            max_latency_ms=100,
        )
        result = route_once(make_router([good_model]), good_req, now_ms=1000)
        require_ok(result, "valid_boundary")
        require(result["model_id"] == "m_ok",
                "valid boundary model should be selected")

    run_check("hard_constraints_and_filtering", check_hard_constraints)

    def check_policies_and_cost_rounding():
        require(ROUTER_CLS is not None, "Router unavailable")

        models = [
            base_model(
                "m_cost",
                input_cost_cents_per_1k=1,
                output_cost_cents_per_1k=0,
                latency_ms=500,
                quality_tier=1,
                region="us",
            ),
            base_model(
                "m_latency",
                input_cost_cents_per_1k=5,
                output_cost_cents_per_1k=0,
                latency_ms=100,
                quality_tier=2,
                region="us",
            ),
            base_model(
                "m_quality",
                input_cost_cents_per_1k=4,
                output_cost_cents_per_1k=0,
                latency_ms=900,
                quality_tier=5,
                region="us",
            ),
            base_model(
                "m_balanced",
                input_cost_cents_per_1k=2,
                output_cost_cents_per_1k=0,
                latency_ms=300,
                quality_tier=3,
                region="us",
            ),
        ]

        expected = {
            "cost": ("m_cost", 1),
            "latency": ("m_latency", 5),
            "quality": ("m_quality", 4),
            "balanced": ("m_balanced", 2),
        }

        for policy, (expected_id, expected_cost) in expected.items():
            router = make_router(models)
            req = base_request(
                input_tokens=1000,
                output_tokens=0,
                policy=policy,
            )
            result = route_once(router, req, now_ms=1000)
            require_ok(result, "policy_" + policy)
            require(result["model_id"] == expected_id,
                    "policy %s selected %r instead of %r" %
                    (policy, result["model_id"], expected_id))
            require(result["estimated_cost_cents"] == expected_cost,
                    "policy %s cost %r instead of %r" %
                    (policy, result["estimated_cost_cents"], expected_cost))

        # Ceiling verification: ceil((333*17 + 777*29)/1000) = ceil(28.194) = 29
        rounding_model = base_model(
            "m_round",
            input_cost_cents_per_1k=17,
            output_cost_cents_per_1k=29,
            output_tokens=None,
        )
        rounding_model.pop("output_tokens", None)
        rounding_model["context_window"] = 10000
        rounding_req = base_request(
            input_tokens=333,
            output_tokens=777,
            policy="cost",
        )
        result = route_once(make_router([rounding_model]), rounding_req, now_ms=1000)
        require_ok(result, "cost_rounding")
        require(result["estimated_cost_cents"] == 29,
                "expected rounded cost 29, got %r" % result.get("estimated_cost_cents"))

        def choose(models_local, policy):
            req = base_request(
                input_tokens=1000,
                output_tokens=0,
                policy=policy,
            )
            res = route_once(make_router(models_local), req, now_ms=1000)
            require_ok(res, "tie_break_" + policy)
            return res["model_id"]

        # Tie-breaker checks for all policy tuples.
        require(
            choose([
                base_model("a", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=200, quality_tier=5),
                base_model("b", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
            ], "cost") == "b",
            "cost tie should choose lower latency",
        )
        require(
            choose([
                base_model("a", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=3),
                base_model("b", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
            ], "cost") == "b",
            "cost tie after latency should choose higher quality",
        )
        require(
            choose([
                base_model("a", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
                base_model("b", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
            ], "cost") == "a",
            "cost final tie should choose lexicographically smaller id",
        )
        require(
            choose([
                base_model("a", input_cost_cents_per_1k=3, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
                base_model("b", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
            ], "latency") == "b",
            "latency tie should choose lower cost",
        )
        require(
            choose([
                base_model("a", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=3),
                base_model("b", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
            ], "latency") == "b",
            "latency tie after cost should choose higher quality",
        )
        require(
            choose([
                base_model("a", input_cost_cents_per_1k=3, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
                base_model("b", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
            ], "quality") == "b",
            "quality tie should choose lower cost",
        )
        require(
            choose([
                base_model("a", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=200, quality_tier=5),
                base_model("b", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
            ], "quality") == "b",
            "quality tie after cost should choose lower latency",
        )
        require(
            choose([
                base_model("a", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=2),
                base_model("b", input_cost_cents_per_1k=1, output_cost_cents_per_1k=0,
                           latency_ms=200, quality_tier=5),
            ], "balanced") == "b",
            "balanced equal score should choose higher quality",
        )
        require(
            choose([
                base_model("a", input_cost_cents_per_1k=2, output_cost_cents_per_1k=0,
                           latency_ms=100, quality_tier=5),
                base_model("b", input_cost_cents_per_1k=1, output_cost_cents_per_1k=0,
                           latency_ms=200, quality_tier=5),
            ], "balanced") == "a",
            "balanced equal score and quality should choose lower latency",
        )

    run_check("selection_policies_and_cost_rounding", check_policies_and_cost_rounding)

    def check_tenant_budget():
        require(ROUTER_CLS is not None, "Router unavailable")
        calls = []

        def upstream(model_id, request):
            calls.append(model_id)
            return {"ok": True, "output": "ok", "error": None}

        # Initial budget below model cost.
        router = make_router(
            [base_model("m")],
            quotas={"tenants": {"t1": {"budget_cents": 14, "rpm_limit": 10}}},
            upstream=upstream,
        )
        result = route_once(router, base_request(), now_ms=1000)
        require(result.get("status") == "rejected",
                "expected rejected, got %r" % (result,))
        require(result.get("reason") == "tenant_budget_exhausted",
                "expected tenant_budget_exhausted, got %r" % (result,))
        require(len(calls) == 0, "budget-rejected request must not call upstream")

        # Successful deduction makes subsequent eligible model unaffordable.
        calls[:] = []
        router = make_router(
            [base_model("m")],
            quotas={"tenants": {"t1": {"budget_cents": 15, "rpm_limit": 10}}},
            upstream=upstream,
        )
        first = route_once(router, base_request(), now_ms=1000)
        require_ok(first, "budget_first")
        require(len(calls) == 1, "first affordable request should call upstream once")
        second = route_once(router, base_request(request_id="r2"), now_ms=1001)
        require(second.get("status") == "rejected",
                "second request should be rejected for budget")
        require(second.get("reason") == "tenant_budget_exhausted",
                "second request reason should be tenant_budget_exhausted")
        require(len(calls) == 1,
                "budget exhausted request must not call upstream")

    run_check("tenant_budget_enforcement", check_tenant_budget)

    def check_tenant_rpm_window():
        require(ROUTER_CLS is not None, "Router unavailable")
        router = make_router(
            [base_model("m")],
            quotas={"tenants": {"t1": {"budget_cents": 10000, "rpm_limit": 1}}},
        )

        first = route_once(router, base_request(), now_ms=1000)
        require_ok(first, "tenant_rpm_first")

        rejected = route_once(router, base_request(request_id="r2"), now_ms=1001)
        require(rejected.get("status") == "rejected",
                "expected quota rejection, got %r" % (rejected,))
        require(rejected.get("reason") == "quota_exceeded",
                "expected quota_exceeded, got %r" % (rejected,))

        almost = route_once(router, base_request(request_id="r3"), now_ms=60999)
        require(almost.get("status") == "rejected" and
                almost.get("reason") == "quota_exceeded",
                "window must still include timestamp at 59,999ms")

        # At exactly 60,000ms the old record satisfies ts <= now_ms-60000.
        recovered = route_once(router, base_request(request_id="r4"), now_ms=61000)
        require_ok(recovered, "tenant_rpm_exact_boundary_recovery")

    run_check("tenant_rpm_window_boundary", check_tenant_rpm_window)

    def check_model_rpm_failed_calls_and_window():
        require(ROUTER_CLS is not None, "Router unavailable")
        calls = []

        def failing_upstream(model_id, request):
            calls.append(model_id)
            return {"ok": False, "output": None, "error": "upstream-failed"}

        router = make_router(
            [base_model("m", rpm_limit=1)],
            upstream=failing_upstream,
        )

        first = route_once(router, base_request(), now_ms=1000)
        require(first.get("status") == "unavailable",
                "first failing route should be unavailable")
        require(first.get("reason") == "all_upstreams_failed",
                "first failing route should use all_upstreams_failed")
        require(len(first.get("attempts", [])) == 1,
                "first failing route must contain one attempt")
        require(len(calls) == 1, "failed upstream must be called once")

        # The failed call occupies the model RPM window.
        second = route_once(router, base_request(request_id="r2"), now_ms=1001)
        require_no_eligible(second, "failed_call_model_rpm")
        require(len(calls) == 1,
                "model filtered by RPM must not invoke upstream again")

        # The model RPM window also expires at exactly 60,000ms.
        third = route_once(router, base_request(request_id="r3"), now_ms=61000)
        require(third.get("status") == "unavailable" and
                third.get("reason") == "all_upstreams_failed",
                "model should be callable again after its 60,000ms window expires")
        require(len(calls) == 2, "model should be invoked again after RPM expiry")

    run_check("model_rpm_counts_failures_and_expiry",
              check_model_rpm_failed_calls_and_window)

    def check_fallback_and_attempts():
        require(ROUTER_CLS is not None, "Router unavailable")
        calls = []

        def upstream(model_id, request):
            calls.append((model_id, request.get("request_id")))
            if model_id == "m_first":
                return {"ok": False, "output": None, "error": "boom"}
            return {"ok": True, "output": "second-output", "error": None}

        models = [
            base_model(
                "m_first",
                input_cost_cents_per_1k=1,
                output_cost_cents_per_1k=0,
                latency_ms=100,
                region="us",
            ),
            base_model(
                "m_second",
                input_cost_cents_per_1k=2,
                output_cost_cents_per_1k=0,
                latency_ms=200,
                region="eu",
            ),
        ]
        req = base_request(input_tokens=1000, output_tokens=0, policy="cost")
        router = make_router(models, upstream=upstream)
        result = route_once(router, req, now_ms=1000)
        require_ok(result, "fallback")
        require(result["model_id"] == "m_second",
                "fallback should select second candidate")
        require(result["region"] == "eu",
                "response region must match selected model")
        require(result["estimated_cost_cents"] == 2,
                "estimated cost must match selected second model")
        require(result["fallback_used"] is True,
                "fallback_used must be true when second candidate is used")
        attempts = result["attempts"]
        require(len(attempts) == 2,
                "attempts must include failed first and successful second")
        require([a.get("model_id") for a in attempts] == ["m_first", "m_second"],
                "attempt model order is incorrect: %r" % (attempts,))
        require(attempts[0].get("ok") is False and
                attempts[0].get("error") == "boom",
                "first failed attempt details are incorrect")
        require(attempts[1].get("ok") is True and
                attempts[1].get("error") is None,
                "second successful attempt details are incorrect")
        require(len(calls) == 2, "both candidates should be invoked")

        # Primary candidate succeeds: fallback_used false and one attempt.
        router = make_router(models, upstream=ok_upstream)
        result = route_once(router, req, now_ms=1000)
        require_ok(result, "primary_success")
        require(result["model_id"] == "m_first",
                "primary success should select first candidate")
        require(result["fallback_used"] is False,
                "fallback_used must be false for first candidate")
        require(len(result["attempts"]) == 1,
                "primary success should have one attempt")

    run_check("fallback_and_attempt_logging", check_fallback_and_attempts)

    def check_circuit_breaker():
        require(ROUTER_CLS is not None, "Router unavailable")
        state = {"fail": True}
        calls = []

        def upstream(model_id, request):
            calls.append(model_id)
            if state["fail"]:
                return {"ok": False, "output": None, "error": "hard-fail"}
            return {"ok": True, "output": "recovered", "error": None}

        router = make_router(
            [base_model("m_cb", rpm_limit=1000)],
            upstream=upstream,
        )

        first = route_once(router, base_request(request_id="cb1"), now_ms=1000)
        require(first.get("reason") == "all_upstreams_failed",
                "first circuit test request should fail upstream")
        second = route_once(router, base_request(request_id="cb2"), now_ms=1001)
        require(second.get("reason") == "all_upstreams_failed",
                "second circuit test request should fail upstream")
        require(len(calls) == 2, "two consecutive failures must invoke upstream twice")

        third = route_once(router, base_request(request_id="cb3"), now_ms=1002)
        require_no_eligible(third, "circuit_open")
        require(len(calls) == 2,
                "open circuit must skip the model without upstream invocation")

        # Breaker opened at now=1001, so it expires at now=61001.
        state["fail"] = False
        recovered = route_once(router, base_request(request_id="cb4"), now_ms=61001)
        require_ok(recovered, "circuit_recovery")
        require(recovered["model_id"] == "m_cb",
                "recovered request should select the model")
        require(len(calls) == 3,
                "expired breaker must allow a new upstream call")

        # Success above must reset consecutive failure count.
        state["fail"] = True
        single_failure = route_once(
            router, base_request(request_id="cb5"), now_ms=61002
        )
        require(single_failure.get("reason") == "all_upstreams_failed",
                "post-recovery single failure should fail normally")
        state["fail"] = False
        after_reset = route_once(
            router, base_request(request_id="cb6"), now_ms=61003
        )
        require_ok(after_reset, "failure_count_reset")
        require(len(calls) == 5,
                "single failure after reset must not reopen circuit breaker")

    run_check("circuit_breaker_open_and_recovery", check_circuit_breaker)

    def check_http_server():
        require(ROUTER_CLS is not None and CREATE_SERVER is not None,
                "gateway exports unavailable")

        def http_upstream(model_id, request):
            if request.get("request_id") == "fail-request":
                return {"ok": False, "output": None, "error": "http-upstream-fail"}
            return {"ok": True, "output": "http-ok", "error": None}

        model = base_model(
            "http-m",
            input_cost_cents_per_1k=5,
            output_cost_cents_per_1k=0,
            latency_ms=100,
            rpm_limit=1000,
            region="us",
        )
        quotas = {
            "tenants": {
                "t_ok": {"budget_cents": 1000, "rpm_limit": 10},
                "t_quota": {"budget_cents": 1000, "rpm_limit": 1},
                "t_budget": {"budget_cents": 4, "rpm_limit": 10},
            }
        }
        router = make_router(
            [model],
            quotas=quotas,
            upstream=http_upstream,
            clock=FixedClock(5000),
        )

        server = None
        thread = None
        try:
            server = CREATE_SERVER(router, host="127.0.0.1", port=0)
            require(hasattr(server, "serve_forever"), "server needs serve_forever()")
            require(hasattr(server, "shutdown"), "server needs shutdown()")
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            deadline = time.time() + 5.0
            health_ready = False
            while time.time() < deadline:
                try:
                    status, body = http_call(port, "GET", "/health")
                    if status == 200:
                        health_ready = True
                        break
                except Exception:
                    time.sleep(0.05)
            require(health_ready, "HTTP server did not become ready")
            require(safe_get_json(body) == {"status": "ok"},
                    "GET /health body must be {\"status\":\"ok\"}")

            def post_json(request_obj):
                payload = json.dumps(request_obj).encode("utf-8")
                status, body = http_call(
                    port,
                    "POST",
                    "/v1/route",
                    body=payload,
                    headers={"Content-Type": "application/json"},
                )
                parsed = None
                if body:
                    try:
                        parsed = safe_get_json(body)
                    except Exception:
                        parsed = None
                return status, parsed

            def http_req(request_id, tenant, **overrides):
                obj = {
                    "request_id": request_id,
                    "tenant": tenant,
                    "input_tokens": 1000,
                    "output_tokens": 0,
                    "modality": "text",
                    "requires_tools": False,
                    "policy": "cost",
                }
                obj.update(overrides)
                return obj

            # 200 success
            status, parsed = post_json(http_req("http-ok", "t_ok"))
            require(status == 200, "expected 200, got %s (%r)" % (status, parsed))
            require(isinstance(parsed, dict) and parsed.get("status") == "ok",
                    "200 response body must be ok result JSON")
            for key in (
                "request_id",
                "status",
                "model_id",
                "region",
                "estimated_cost_cents",
                "fallback_used",
                "attempts",
            ):
                require(key in parsed, "200 response missing key %s" % key)
            require(parsed["estimated_cost_cents"] == 5,
                    "HTTP estimated cost should be 5")

            # First t_quota request succeeds, second hits tenant RPM -> 429.
            status1, parsed1 = post_json(http_req("q1", "t_quota"))
            require(status1 == 200 and parsed1.get("status") == "ok",
                    "first t_quota request should succeed")
            status2, parsed2 = post_json(http_req("q2", "t_quota"))
            require(status2 == 429,
                    "tenant quota rejection must map to 429, got %s" % status2)
            require(isinstance(parsed2, dict) and
                    parsed2.get("status") == "rejected" and
                    parsed2.get("reason") == "quota_exceeded",
                    "429 quota body is incorrect: %r" % (parsed2,))

            # Budget exhaustion also maps to 429.
            status_b, parsed_b = post_json(http_req("budget1", "t_budget"))
            require(status_b == 429,
                    "budget rejection must map to 429, got %s" % status_b)
            require(isinstance(parsed_b, dict) and
                    parsed_b.get("status") == "rejected" and
                    parsed_b.get("reason") == "tenant_budget_exhausted",
                    "429 budget body is incorrect: %r" % (parsed_b,))

            # No eligible model -> 503.
            status_ne, parsed_ne = post_json(
                http_req("no-eligible", "t_ok", modality="audio")
            )
            require(status_ne == 503,
                    "no_eligible_model must map to 503, got %s" % status_ne)
            require(isinstance(parsed_ne, dict) and
                    parsed_ne.get("status") == "unavailable" and
                    parsed_ne.get("reason") == "no_eligible_model",
                    "503 no-eligible body is incorrect: %r" % (parsed_ne,))

            # All upstreams failed -> 503 with attempts.
            status_fail, parsed_fail = post_json(
                http_req("fail-request", "t_ok")
            )
            require(status_fail == 503,
                    "all_upstreams_failed must map to 503, got %s" % status_fail)
            require(isinstance(parsed_fail, dict) and
                    parsed_fail.get("status") == "unavailable" and
                    parsed_fail.get("reason") == "all_upstreams_failed",
                    "503 all-failed body is incorrect: %r" % (parsed_fail,))
            require(isinstance(parsed_fail.get("attempts"), list) and
                    len(parsed_fail["attempts"]) == 1,
                    "503 all-failed response must include attempts")

            # Malformed JSON -> 400.
            status_bad, _ = http_call(
                port,
                "POST",
                "/v1/route",
                body=b"{not valid json",
                headers={"Content-Type": "application/json"},
            )
            require(status_bad == 400,
                    "malformed JSON must return 400, got %s" % status_bad)

        finally:
            if server is not None:
                try:
                    server.shutdown()
                except Exception:
                    pass
                try:
                    server.server_close()
                except Exception:
                    pass
            if thread is not None:
                thread.join(timeout=5.0)
                require(not thread.is_alive(),
                        "HTTP server thread must exit after shutdown")

    run_check("http_endpoints_statuses_and_shutdown", check_http_server)

    def check_invalid_requests_and_determinism():
        require(ROUTER_CLS is not None, "Router unavailable")

        invalid_cases = [
            base_request(policy="unknown-policy"),
            base_request(input_tokens=-1),
            base_request(output_tokens=-1),
            base_request(tenant="missing-tenant"),
        ]
        router = make_router(
            [base_model("m")],
            quotas={"tenants": {"t1": {"budget_cents": 10000, "rpm_limit": 100}}},
        )
        for index, request in enumerate(invalid_cases):
            raised = False
            try:
                route_once(router, request, now_ms=1000 + index)
            except ValueError:
                raised = True
            require(raised, "invalid request must raise ValueError: %r" % (request,))

        # Identical fresh state gives identical result.
        models = [
            base_model(
                "m1",
                input_cost_cents_per_1k=1,
                output_cost_cents_per_1k=0,
                latency_ms=50,
            ),
            base_model(
                "m2",
                input_cost_cents_per_1k=2,
                output_cost_cents_per_1k=0,
                latency_ms=20,
            ),
        ]
        quotas = {"tenants": {"t1": {"budget_cents": 10000, "rpm_limit": 100}}}
        request = base_request(input_tokens=1000, output_tokens=0, policy="balanced")
        result_a = route_once(
            make_router(models, quotas=quotas, clock=FixedClock(1000)),
            request,
            now_ms=1000,
        )
        result_b = route_once(
            make_router(models, quotas=quotas, clock=FixedClock(1000)),
            request,
            now_ms=1000,
        )
        require(result_a == result_b,
                "same request on unchanged initial state must produce identical result")

        # Rejected no-eligible request does not change state; repeated result equal.
        router = make_router([base_model("m", health="down")])
        r1 = route_once(router, base_request(), now_ms=1000)
        r2 = route_once(router, base_request(), now_ms=1000)
        require(r1 == r2,
                "no-eligible requests on unchanged state must be deterministic")

    run_check("invalid_requests_and_determinism",
              check_invalid_requests_and_determinism)

    with tempfile.TemporaryDirectory(prefix="gateway-check-") as temp_dir:
        def check_cli_server():
            require(ROUTER_CLS is not None, "gateway unavailable")
            models = [base_model("cli-m")]
            quotas = {"tenants": {"t1": {"budget_cents": 10000, "rpm_limit": 100}}}
            models_path = os.path.join(temp_dir, "models.json")
            quotas_path = os.path.join(temp_dir, "quotas.json")
            with open(models_path, "w", encoding="utf-8") as f:
                json.dump(models, f)
            with open(quotas_path, "w", encoding="utf-8") as f:
                json.dump(quotas, f)

            port = free_tcp_port()
            env = os.environ.copy()
            existing_pythonpath = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                WORKSPACE if not existing_pythonpath
                else WORKSPACE + os.pathsep + existing_pythonpath
            )
            env["PYTHONDONTWRITEBYTECODE"] = "1"

            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "gateway.server",
                    "--models",
                    models_path,
                    "--quotas",
                    quotas_path,
                    "--port",
                    str(port),
                ],
                cwd=WORKSPACE,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            healthy = False
            try:
                deadline = time.time() + 8.0
                while time.time() < deadline:
                    if proc.poll() is not None:
                        break
                    try:
                        status, body = http_call(
                            port, "GET", "/health", timeout=0.6
                        )
                        if status == 200 and safe_get_json(body) == {"status": "ok"}:
                            healthy = True
                            break
                    except Exception:
                        time.sleep(0.1)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    stdout, stderr = proc.communicate(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    stdout, stderr = proc.communicate()

            if not healthy:
                detail = (stderr or stdout or "").strip()
                if len(detail) > 800:
                    detail = detail[-800:]
                raise AssertionError(
                    "python -m gateway.server did not serve /health; output=%r" % detail
                )

        run_check("cli_module_server_health", check_cli_server)

        def check_pytest_suite():
            env = os.environ.copy()
            existing_pythonpath = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                WORKSPACE if not existing_pythonpath
                else WORKSPACE + os.pathsep + existing_pythonpath
            )
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            basetemp = os.path.join(temp_dir, "pytest-basetemp")
            os.makedirs(basetemp, exist_ok=True)

            cmd = [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "--basetemp",
                basetemp,
                "tests",
            ]
            try:
                completed = subprocess.run(
                    cmd,
                    cwd=WORKSPACE,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=120,
                )
            except subprocess.TimeoutExpired as exc:
                raise AssertionError("pytest timed out after 120s") from exc

            if completed.returncode != 0:
                output = ((completed.stdout or "") + "\n" +
                          (completed.stderr or "")).strip()
                if len(output) > 1000:
                    output = output[-1000:]
                raise AssertionError(
                    "pytest -q tests failed with exit code %d: %s" %
                    (completed.returncode, output)
                )

        run_check("provided_pytest_suite", check_pytest_suite)

    emit_and_exit()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        CHECKS.append({"name": "check_script_integrity", "pass": False})
        FAILURES.append("check_script_integrity: %s: %s" %
                        (type(exc).__name__, exc))
        emit_and_exit()
