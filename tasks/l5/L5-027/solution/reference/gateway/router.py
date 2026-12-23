import math
import numbers
import threading
import time
from collections import deque


WINDOW_MS = 60_000
CIRCUIT_FAILURE_THRESHOLD = 2
CIRCUIT_OPEN_MS = 60_000
VALID_POLICIES = {"cost", "latency", "quality", "balanced"}


def _default_upstream(model_id, request):
    import mock_upstream

    return mock_upstream.call(model_id, request)


def _is_finite_number(value):
    return (
        isinstance(value, numbers.Real)
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


class Router:
    """Selects a model, handles quotas, fallback, and circuit breaking."""

    def __init__(self, models, quotas, upstream=None, clock=None):
        if isinstance(models, dict):
            embedded = models.get("models")
            if isinstance(embedded, list):
                models = embedded
            else:
                models = list(models.values())

        self._models = [dict(model) for model in models]
        self._upstream = upstream if upstream is not None else _default_upstream
        self._clock = clock if clock is not None else (lambda: time.monotonic() * 1000.0)
        self._lock = threading.RLock()

        if not isinstance(quotas, dict) or not isinstance(quotas.get("tenants"), dict):
            raise ValueError("quotas must contain a tenants object")

        self._tenant_rpm_limit = {}
        self._remaining_budget = {}
        for tenant, config in quotas["tenants"].items():
            if not isinstance(config, dict):
                raise ValueError(f"invalid quota config for tenant: {tenant}")
            self._tenant_rpm_limit[tenant] = int(config["rpm_limit"])
            self._remaining_budget[tenant] = int(config["budget_cents"])

        self._tenant_call_times = {}
        self._model_call_times = {}
        self._consecutive_failures = {}
        self._circuit_until = {}

    def route(self, request, now_ms=None):
        with self._lock:
            self._validate_request(request)

            now = self._clock() if now_ms is None else now_ms
            if not _is_finite_number(now):
                raise ValueError("now_ms must be a finite number")

            request_id = request["request_id"]
            tenant = request["tenant"]
            policy = request["policy"]

            tenant_times = self._tenant_call_times.setdefault(tenant, deque())
            cutoff = now - WINDOW_MS
            while tenant_times and tenant_times[0] <= cutoff:
                tenant_times.popleft()

            if len(tenant_times) >= self._tenant_rpm_limit[tenant]:
                return {
                    "request_id": request_id,
                    "status": "rejected",
                    "reason": "quota_exceeded",
                }

            total_tokens = request["input_tokens"] + request["output_tokens"]
            modality = request["modality"]
            requires_tools = request["requires_tools"]
            requested_region = request.get("region")
            max_cost = request.get("max_cost_cents")
            max_latency = request.get("max_latency_ms")

            eligible = []

            for model in self._models:
                model_id = model["id"]

                if model.get("health") == "down":
                    continue
                if model["context_window"] < total_tokens:
                    continue
                if modality not in model["modalities"]:
                    continue
                if requires_tools and not model["supports_tools"]:
                    continue
                if (
                    requested_region is not None
                    and model["region"] != requested_region
                    and model["region"] != "global"
                ):
                    continue

                latency = model["latency_ms"]
                if max_latency is not None and latency > max_latency:
                    continue

                cost_cents = self._estimate_cost(model, request)
                if max_cost is not None and cost_cents > max_cost:
                    continue

                model_times = self._model_call_times.setdefault(model_id, deque())
                while model_times and model_times[0] <= cutoff:
                    model_times.popleft()

                if len(model_times) >= model["rpm_limit"]:
                    continue

                if self._circuit_is_open(model_id, now):
                    continue

                eligible.append(
                    {
                        "model": model,
                        "cost_cents": cost_cents,
                    }
                )

            if not eligible:
                return {
                    "request_id": request_id,
                    "status": "unavailable",
                    "reason": "no_eligible_model",
                }

            remaining_budget = self._remaining_budget[tenant]
            affordable = [
                candidate
                for candidate in eligible
                if candidate["cost_cents"] <= remaining_budget
            ]

            if not affordable:
                return {
                    "request_id": request_id,
                    "status": "rejected",
                    "reason": "tenant_budget_exhausted",
                }

            candidates = sorted(
                affordable,
                key=lambda candidate: self._sort_key(policy, candidate),
            )

            attempts = []

            for index, candidate in enumerate(candidates):
                model = candidate["model"]
                model_id = model["id"]
                cost_cents = candidate["cost_cents"]

                model_times = self._model_call_times.setdefault(model_id, deque())
                model_times.append(now)

                try:
                    response = self._upstream(model_id, request)
                except Exception as exc:
                    ok = False
                    error = str(exc)
                else:
                    if isinstance(response, dict):
                        ok = bool(response.get("ok"))
                        error = None if ok else response.get("error")
                    else:
                        ok = False
                        error = "invalid_upstream_response"

                attempts.append(
                    {
                        "model_id": model_id,
                        "ok": ok,
                        "error": error,
                    }
                )

                if ok:
                    tenant_times.append(now)
                    self._remaining_budget[tenant] -= cost_cents
                    self._consecutive_failures[model_id] = 0
                    self._circuit_until.pop(model_id, None)

                    return {
                        "request_id": request_id,
                        "status": "ok",
                        "model_id": model_id,
                        "region": model["region"],
                        "estimated_cost_cents": cost_cents,
                        "fallback_used": index > 0,
                        "attempts": attempts,
                    }

                failure_count = self._consecutive_failures.get(model_id, 0) + 1
                self._consecutive_failures[model_id] = failure_count
                if failure_count >= CIRCUIT_FAILURE_THRESHOLD:
                    self._circuit_until[model_id] = now + CIRCUIT_OPEN_MS

            return {
                "request_id": request_id,
                "status": "unavailable",
                "reason": "all_upstreams_failed",
                "attempts": attempts,
            }

    def _validate_request(self, request):
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")

        required_fields = (
            "request_id",
            "tenant",
            "input_tokens",
            "output_tokens",
            "modality",
            "requires_tools",
            "policy",
        )
        for field in required_fields:
            if field not in request:
                raise ValueError(f"missing required field: {field}")

        tenant = request["tenant"]
        if not isinstance(tenant, str) or tenant not in self._tenant_rpm_limit:
            raise ValueError("unknown tenant")

        input_tokens = request["input_tokens"]
        output_tokens = request["output_tokens"]
        if not _is_finite_number(input_tokens) or input_tokens < 0:
            raise ValueError("input_tokens must be a non-negative number")
        if not _is_finite_number(output_tokens) or output_tokens < 0:
            raise ValueError("output_tokens must be a non-negative number")

        if not isinstance(request["modality"], str):
            raise ValueError("modality must be a string")
        if not isinstance(request["requires_tools"], bool):
            raise ValueError("requires_tools must be a boolean")
        if request["policy"] not in VALID_POLICIES:
            raise ValueError("unknown policy")

        max_cost = request.get("max_cost_cents")
        if max_cost is not None and (
            not _is_finite_number(max_cost) or max_cost < 0
        ):
            raise ValueError("max_cost_cents must be a non-negative number")

        max_latency = request.get("max_latency_ms")
        if max_latency is not None and (
            not _is_finite_number(max_latency) or max_latency < 0
        ):
            raise ValueError("max_latency_ms must be a non-negative number")

        if "region" in request and request["region"] is not None:
            if not isinstance(request["region"], str):
                raise ValueError("region must be a string")

    @staticmethod
    def _estimate_cost(model, request):
        numerator = (
            request["input_tokens"] * model["input_cost_cents_per_1k"]
            + request["output_tokens"] * model["output_cost_cents_per_1k"]
        )
        return int(math.ceil(numerator / 1000))

    def _circuit_is_open(self, model_id, now):
        until = self._circuit_until.get(model_id)
        if until is None:
            return False
        if now < until:
            return True

        self._circuit_until.pop(model_id, None)
        self._consecutive_failures[model_id] = 0
        return False

    @staticmethod
    def _sort_key(policy, candidate):
        model = candidate["model"]
        cost = candidate["cost_cents"]
        latency = model["latency_ms"]
        quality = model["quality_tier"]
        model_id = model["id"]

        if policy == "cost":
            return (cost, latency, -quality, model_id)
        if policy == "latency":
            return (latency, cost, -quality, model_id)
        if policy == "quality":
            return (-quality, cost, latency, model_id)

        balanced_cost = cost + math.ceil(latency / 100)
        return (balanced_cost, -quality, latency, model_id)
