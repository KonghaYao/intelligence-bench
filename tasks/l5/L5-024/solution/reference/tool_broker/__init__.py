import copy


_VALID_TYPES = {"string", "integer", "boolean"}
_VALID_HEALTH = {"healthy", "degraded", "down"}
_SCHEMA_KEYS = {"type", "required", "default", "min", "max", "max_length", "enum"}


def _is_int(value):
    return type(value) is int


def _enum_contains(values, value):
    for item in values:
        if type(item) is type(value) and item == value:
            return True
    return False


def _valid_schema_value(value, rule):
    if "type" in rule:
        field_type = rule["type"]
        if field_type == "string":
            if not isinstance(value, str):
                return False
        elif field_type == "integer":
            if not _is_int(value):
                return False
        elif field_type == "boolean":
            if type(value) is not bool:
                return False

    if "enum" in rule and not _enum_contains(rule["enum"], value):
        return False

    field_type = rule.get("type")
    if field_type == "string" and "max_length" in rule:
        if len(value) > rule["max_length"]:
            return False
    if field_type == "integer":
        if "min" in rule and value < rule["min"]:
            return False
        if "max" in rule and value > rule["max"]:
            return False
    return True


def _validate_schema(schema):
    if not isinstance(schema, dict):
        raise ValueError("input_schema must be an object")

    for field_name, rule in schema.items():
        if not isinstance(field_name, str) or not field_name:
            raise ValueError("schema field names must be non-empty strings")
        if not isinstance(rule, dict):
            raise ValueError("schema field rule must be an object")

        unknown_keys = set(rule.keys()) - _SCHEMA_KEYS
        if unknown_keys:
            raise ValueError(
                "unknown schema keys: " + ", ".join(sorted(unknown_keys))
            )

        if "type" in rule and rule["type"] not in _VALID_TYPES:
            raise ValueError("invalid schema type")
        if "required" in rule and type(rule["required"]) is not bool:
            raise ValueError("required must be boolean")
        if "max_length" in rule:
            value = rule["max_length"]
            if not _is_int(value) or value < 0:
                raise ValueError("max_length must be a non-negative integer")
        if "min" in rule:
            value = rule["min"]
            if type(value) not in (int, float) or isinstance(value, bool):
                raise ValueError("min must be numeric")
        if "max" in rule:
            value = rule["max"]
            if type(value) not in (int, float) or isinstance(value, bool):
                raise ValueError("max must be numeric")
        if "min" in rule and "max" in rule and rule["min"] > rule["max"]:
            raise ValueError("min cannot exceed max")
        if "enum" in rule and not isinstance(rule["enum"], list):
            raise ValueError("enum must be a list")
        if "default" in rule and not _valid_schema_value(rule["default"], rule):
            raise ValueError("default does not satisfy schema rule")


def _validate_tools(tools):
    if not isinstance(tools, list):
        raise ValueError("tools must be a list")

    required_fields = (
        "id",
        "capabilities",
        "input_schema",
        "cost_cents",
        "timeout_ms",
        "rate_limit",
        "health",
        "priority",
        "regions",
    )
    seen_ids = set()

    for tool in tools:
        if not isinstance(tool, dict):
            raise ValueError("each tool must be an object")
        for field in required_fields:
            if field not in tool:
                raise ValueError("missing tool field: " + field)

        tool_id = tool["id"]
        if not isinstance(tool_id, str) or not tool_id:
            raise ValueError("tool id must be a non-empty string")
        if tool_id in seen_ids:
            raise ValueError("duplicate tool id: " + tool_id)
        seen_ids.add(tool_id)

        capabilities = tool["capabilities"]
        if not isinstance(capabilities, list) or any(
            not isinstance(item, str) or not item for item in capabilities
        ):
            raise ValueError("capabilities must be a list of non-empty strings")

        _validate_schema(tool["input_schema"])

        if not _is_int(tool["cost_cents"]) or tool["cost_cents"] < 0:
            raise ValueError("cost_cents must be a non-negative integer")
        if not _is_int(tool["timeout_ms"]) or tool["timeout_ms"] < 0:
            raise ValueError("timeout_ms must be a non-negative integer")
        if not _is_int(tool["rate_limit"]) or tool["rate_limit"] < 0:
            raise ValueError("rate_limit must be a non-negative integer")
        if tool["health"] not in _VALID_HEALTH:
            raise ValueError("unknown health: " + str(tool["health"]))
        if not _is_int(tool["priority"]):
            raise ValueError("priority must be an integer")

        regions = tool["regions"]
        if not isinstance(regions, list) or not regions:
            raise ValueError("regions must be a non-empty list")
        if any(not isinstance(region, str) or not region for region in regions):
            raise ValueError("regions must contain non-empty strings")

        if "retries" in tool:
            retries = tool["retries"]
            if not _is_int(retries) or retries < 0:
                raise ValueError("retries must be a non-negative integer")

        if "fallback" in tool:
            fallback = tool["fallback"]
            if not isinstance(fallback, list) or any(
                not isinstance(item, str) or not item for item in fallback
            ):
                raise ValueError("fallback must be a list of tool ids")

        if "simulate_fail_count" in tool:
            fail_count = tool["simulate_fail_count"]
            if not _is_int(fail_count) or fail_count < 0:
                raise ValueError(
                    "simulate_fail_count must be a non-negative integer"
                )


def _validate_requests(requests):
    if not isinstance(requests, list):
        raise ValueError("requests must be a list")

    for request in requests:
        if not isinstance(request, dict):
            raise ValueError("each request must be an object")
        for field in ("id", "capability", "input"):
            if field not in request:
                raise ValueError("missing request field: " + field)

        request_id = request["id"]
        valid_id = isinstance(request_id, str) and bool(request_id)
        valid_id = valid_id or _is_int(request_id)
        if not valid_id:
            raise ValueError("request id must be a non-empty string or integer")

        capability = request["capability"]
        if not isinstance(capability, str) or not capability:
            raise ValueError("request capability must be a non-empty string")
        if not isinstance(request["input"], dict):
            raise ValueError("request input must be an object")

        constraints = request.get("constraints", {})
        if not isinstance(constraints, dict):
            raise ValueError("constraints must be an object")

        for key in ("max_cost_cents", "max_timeout_ms", "max_retries"):
            if key in constraints:
                value = constraints[key]
                if not _is_int(value) or value < 0:
                    raise ValueError(key + " must be a non-negative integer")

        if "region" in constraints:
            region = constraints["region"]
            if not isinstance(region, str) or not region:
                raise ValueError("constraint region must be a non-empty string")

        preferred_tool = request.get("preferred_tool")
        if preferred_tool is not None and not isinstance(preferred_tool, str):
            raise ValueError("preferred_tool must be a string")


def _normalize_input(data, schema):
    if not isinstance(data, dict):
        return False, None

    for key in data:
        if key not in schema:
            return False, None

    normalized = {}
    for field_name, rule in schema.items():
        if field_name in data:
            value = data[field_name]
        elif "default" in rule:
            value = copy.deepcopy(rule["default"])
        elif rule.get("required", False):
            return False, None
        else:
            continue

        if not _valid_schema_value(value, rule):
            return False, None
        normalized[field_name] = value

    return True, normalized


def dispatch(requests, tools, budget_cents=None, runner=None):
    _validate_tools(tools)
    _validate_requests(requests)

    if budget_cents is not None:
        if not _is_int(budget_cents) or budget_cents < 0:
            raise ValueError("budget_cents must be a non-negative integer")
    if runner is not None and not callable(runner):
        raise ValueError("runner must be callable")

    sorted_tools = sorted(
        tools,
        key=lambda tool: (
            tool["cost_cents"],
            tool["timeout_ms"],
            tool["priority"],
            tool["id"],
        ),
    )
    tool_map = {tool["id"]: tool for tool in tools}
    remaining_quota = {tool["id"]: tool["rate_limit"] for tool in tools}

    known_capabilities = set()
    for tool in tools:
        known_capabilities.update(tool["capabilities"])

    budget_left = budget_cents
    results = []

    def invoke(tool_id, payload):
        nonlocal runner
        if runner is None:
            import mock_tools

            runner = mock_tools.call_tool
        return runner(tool_id, payload)

    for request in requests:
        request_id = request["id"]
        capability = request["capability"]
        request_input = request["input"]
        constraints = request.get("constraints", {})

        max_cost = constraints.get("max_cost_cents")
        max_timeout = constraints.get("max_timeout_ms")
        region = constraints.get("region")
        max_retries = constraints.get("max_retries", 1)

        if capability not in known_capabilities:
            results.append(
                {
                    "request_id": request_id,
                    "status": "failed",
                    "reason": "validation_error",
                    "attempts": [],
                }
            )
            continue

        attempts = []
        tried_tools = set()
        schema_cache = {}

        def hard_eligible(tool):
            tool_id = tool["id"]
            if capability not in tool["capabilities"]:
                return False
            if tool["health"] == "down":
                return False
            if region is not None:
                regions = tool["regions"]
                if "global" not in regions and region not in regions:
                    return False
            if max_cost is not None and tool["cost_cents"] > max_cost:
                return False
            if max_timeout is not None and tool["timeout_ms"] > max_timeout:
                return False
            if remaining_quota[tool_id] <= 0:
                return False
            return True

        def schema_for(tool):
            tool_id = tool["id"]
            if tool_id not in schema_cache:
                schema_cache[tool_id] = _normalize_input(
                    request_input, tool["input_schema"]
                )
            return schema_cache[tool_id]

        def pick(candidate_tools):
            for tool in candidate_tools:
                tool_id = tool["id"]
                if tool_id in tried_tools:
                    continue
                if not hard_eligible(tool):
                    continue
                valid, payload = schema_for(tool)
                if not valid:
                    continue
                if budget_left is not None and tool["cost_cents"] > budget_left:
                    continue
                return tool, payload
            return None, None

        hard_candidates = [tool for tool in tools if hard_eligible(tool)]
        if not hard_candidates:
            results.append(
                {
                    "request_id": request_id,
                    "status": "failed",
                    "reason": "no_eligible_tool",
                    "attempts": attempts,
                }
            )
            continue

        any_schema_valid = False
        for tool in hard_candidates:
            valid, _ = schema_for(tool)
            if valid:
                any_schema_valid = True
                break

        if not any_schema_valid:
            results.append(
                {
                    "request_id": request_id,
                    "status": "failed",
                    "reason": "validation_error",
                    "attempts": attempts,
                }
            )
            continue

        selected_tool = None
        selected_payload = None
        pending_fallbacks = []

        preferred_id = request.get("preferred_tool")
        if preferred_id is not None and preferred_id in tool_map:
            selected_tool, selected_payload = pick([tool_map[preferred_id]])

        if selected_tool is None:
            selected_tool, selected_payload = pick(sorted_tools)

        if selected_tool is None:
            results.append(
                {
                    "request_id": request_id,
                    "status": "failed",
                    "reason": "budget_exhausted",
                    "attempts": attempts,
                }
            )
            continue

        while True:
            tool = selected_tool
            payload = selected_payload
            tool_id = tool["id"]
            tried_tools.add(tool_id)

            tool_retries = tool.get("retries", 0)
            retry_cap = min(tool_retries, max_retries)
            call_limit = 1 + retry_cap
            attempt_number = 0
            success = False
            success_output = None

            while (
                attempt_number < call_limit
                and remaining_quota[tool_id] > 0
            ):
                attempt_number += 1
                remaining_quota[tool_id] -= 1

                call_payload = copy.deepcopy(payload)
                try:
                    response = invoke(tool_id, call_payload)
                except Exception as exc:
                    response = {
                        "ok": False,
                        "output": None,
                        "error": str(exc),
                    }

                if not isinstance(response, dict):
                    ok = False
                    output = None
                    error = "runner returned a non-object result"
                else:
                    ok = bool(response.get("ok"))
                    if ok:
                        output = response.get("output")
                        error = None
                    else:
                        output = None
                        raw_error = response.get("error")
                        if raw_error is None or isinstance(raw_error, str):
                            error = raw_error
                        else:
                            error = str(raw_error)

                attempts.append(
                    {
                        "tool_id": tool_id,
                        "attempt": attempt_number,
                        "ok": ok,
                        "error": error,
                    }
                )

                if ok:
                    success = True
                    success_output = output
                    break

            if success:
                if budget_left is not None:
                    budget_left -= tool["cost_cents"]

                used_tool_ids = {item["tool_id"] for item in attempts}
                fallback_used = len(used_tool_ids) > 1

                results.append(
                    {
                        "request_id": request_id,
                        "status": "success",
                        "tool_id": tool_id,
                        "payload": payload,
                        "output": success_output,
                        "cost_cents": tool["cost_cents"],
                        "attempts": attempts,
                        "fallback_used": fallback_used,
                    }
                )
                break

            # Exhaust the failed tool's fallback list before considering the
            # remaining ranked candidates. If a fallback tool also fails, its
            # own fallback entries take precedence over parent fallback entries.
            queued_ids = {candidate["id"] for candidate in pending_fallbacks}
            new_fallback_tools = []
            for fallback_id in tool.get("fallback", []):
                fallback_tool = tool_map.get(fallback_id)
                if fallback_tool is None:
                    continue
                fallback_tool_id = fallback_tool["id"]
                if fallback_tool_id in tried_tools or fallback_tool_id in queued_ids:
                    continue
                new_fallback_tools.append(fallback_tool)
                queued_ids.add(fallback_tool_id)
            pending_fallbacks = new_fallback_tools + pending_fallbacks

            next_tool, next_payload = pick(pending_fallbacks)
            if next_tool is None:
                pending_fallbacks = []
                next_tool, next_payload = pick(sorted_tools)

            if next_tool is None:
                budget_blocks_remaining = False
                if budget_left is not None:
                    for candidate in tools:
                        candidate_id = candidate["id"]
                        if candidate_id in tried_tools:
                            continue
                        if not hard_eligible(candidate):
                            continue
                        valid, _ = schema_for(candidate)
                        if (
                            valid
                            and candidate["cost_cents"] > budget_left
                        ):
                            budget_blocks_remaining = True
                            break

                reason = (
                    "budget_exhausted"
                    if budget_blocks_remaining
                    else "all_attempts_failed"
                )
                results.append(
                    {
                        "request_id": request_id,
                        "status": "failed",
                        "reason": reason,
                        "attempts": attempts,
                    }
                )
                break

            selected_tool = next_tool
            selected_payload = next_payload

    return {"results": results}


__all__ = ["dispatch"]
