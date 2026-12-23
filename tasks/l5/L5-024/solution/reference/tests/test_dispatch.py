import copy

import pytest

from tool_broker import dispatch
from tool_broker.cli import main


def make_tool(tool_id="t1", **overrides):
    tool = {
        "id": tool_id,
        "capabilities": ["echo"],
        "input_schema": {
            "text": {"type": "string", "required": True}
        },
        "cost_cents": 10,
        "timeout_ms": 100,
        "rate_limit": 10,
        "health": "healthy",
        "priority": 10,
        "regions": ["global"],
        "retries": 0,
        "fallback": [],
    }
    tool.update(overrides)
    return tool


def make_request(request_id="r1", **overrides):
    request = {
        "id": request_id,
        "capability": "echo",
        "input": {"text": "hello"},
        "constraints": {},
    }
    request.update(overrides)
    return request


def test_preferred_tool_and_defaults_and_fallback_on_down():
    preferred = make_tool(
        "preferred",
        cost_cents=100,
        input_schema={
            "text": {"type": "string", "required": True},
            "mode": {"type": "string", "default": "fast"},
        },
    )
    cheaper = make_tool("cheaper", cost_cents=1)
    calls = []

    def runner(tool_id, payload):
        calls.append((tool_id, copy.deepcopy(payload)))
        return {"ok": True, "output": tool_id, "error": None}

    result = dispatch(
        [make_request(preferred_tool="preferred")],
        [cheaper, preferred],
        runner=runner,
    )
    item = result["results"][0]
    assert item["status"] == "success"
    assert item["tool_id"] == "preferred"
    assert item["payload"] == {"text": "hello", "mode": "fast"}
    assert item["fallback_used"] is False

    down_preferred = make_tool("preferred", health="down")
    calls.clear()
    result = dispatch(
        [make_request(preferred_tool="preferred")],
        [cheaper, down_preferred],
        runner=runner,
    )
    assert result["results"][0]["tool_id"] == "cheaper"
    assert calls[0][0] == "cheaper"


def test_validation_errors_do_not_call_runner():
    tool = make_tool()
    requests = [
        make_request("r1", input={}),
        make_request("r2", input={"text": "x", "unknown": 1}),
        make_request("r3", capability="missing-capability"),
    ]
    calls = []

    def runner(tool_id, payload):
        calls.append((tool_id, payload))
        return {"ok": True, "output": None, "error": None}

    result = dispatch(requests, [tool], runner=runner)
    assert [item["reason"] for item in result["results"]] == [
        "validation_error",
        "validation_error",
        "validation_error",
    ]
    assert calls == []


def test_bool_is_not_accepted_as_integer():
    tool = make_tool(
        input_schema={"number": {"type": "integer", "required": True}}
    )
    calls = []

    def runner(tool_id, payload):
        calls.append((tool_id, payload))
        return {"ok": True, "output": None, "error": None}

    result = dispatch(
        [make_request(input={"number": True})],
        [tool],
        runner=runner,
    )
    assert result["results"][0]["reason"] == "validation_error"
    assert calls == []


def test_retry_then_fallback():
    primary = make_tool(
        "primary",
        cost_cents=10,
        retries=2,
        fallback=["fallback"],
    )
    fallback = make_tool("fallback", cost_cents=20)
    calls = []

    def runner(tool_id, payload):
        calls.append(tool_id)
        if tool_id == "primary":
            return {"ok": False, "output": None, "error": "boom"}
        return {"ok": True, "output": "done", "error": None}

    result = dispatch(
        [make_request(constraints={"max_retries": 1})],
        [fallback, primary],
        runner=runner,
    )
    item = result["results"][0]
    assert item["status"] == "success"
    assert item["tool_id"] == "fallback"
    assert [attempt["tool_id"] for attempt in item["attempts"]] == [
        "primary",
        "primary",
        "fallback",
    ]
    assert [attempt["attempt"] for attempt in item["attempts"]] == [1, 2, 1]
    assert item["fallback_used"] is True
    assert calls == ["primary", "primary", "fallback"]


def test_rate_limit_counts_failed_calls():
    tool = make_tool("limited", rate_limit=2, retries=5)
    requests = [
        make_request("r1", constraints={"max_retries": 5}),
        make_request("r2", constraints={"max_retries": 5}),
    ]
    calls = []

    def runner(tool_id, payload):
        calls.append(tool_id)
        return {"ok": False, "output": None, "error": "fail"}

    result = dispatch(requests, [tool], runner=runner)
    first, second = result["results"]
    assert len(calls) == 2
    assert len(first["attempts"]) == 2
    assert first["reason"] == "all_attempts_failed"
    assert second["reason"] == "no_eligible_tool"


def test_budget_selects_cheaper_tools_and_reports_exhaustion():
    cheap = make_tool("cheap", cost_cents=5, rate_limit=2, priority=1)
    expensive = make_tool("expensive", cost_cents=10, rate_limit=10)
    requests = [make_request("r1"), make_request("r2"), make_request("r3")]

    def runner(tool_id, payload):
        return {"ok": True, "output": tool_id, "error": None}

    result = dispatch(
        requests,
        [expensive, cheap],
        budget_cents=10,
        runner=runner,
    )
    items = result["results"]
    assert items[0]["tool_id"] == "cheap"
    assert items[1]["tool_id"] == "cheap"
    assert items[0]["cost_cents"] + items[1]["cost_cents"] == 10
    assert items[2]["status"] == "failed"
    assert items[2]["reason"] == "budget_exhausted"


def test_preferred_over_budget_uses_affordable_sorted_tool():
    preferred = make_tool("preferred", cost_cents=10)
    free = make_tool("free", cost_cents=0)

    def runner(tool_id, payload):
        return {"ok": True, "output": tool_id, "error": None}

    result = dispatch(
        [make_request(preferred_tool="preferred")],
        [preferred, free],
        budget_cents=0,
        runner=runner,
    )
    assert result["results"][0]["tool_id"] == "free"


def test_no_eligible_tool_vs_missing_capability():
    down = make_tool(health="down")
    requests = [
        make_request("r1"),
        make_request("r2", capability="absent"),
    ]
    result = dispatch(requests, [down], runner=lambda *_: None)
    assert result["results"][0]["reason"] == "no_eligible_tool"
    assert result["results"][1]["reason"] == "validation_error"


def test_inputs_are_not_mutated():
    tools = [make_tool()]
    requests = [make_request()]
    tools_before = copy.deepcopy(tools)
    requests_before = copy.deepcopy(requests)

    def runner(tool_id, payload):
        payload["text"] = "mutated by runner"
        return {"ok": True, "output": "ok", "error": None}

    dispatch(requests, tools, runner=runner)
    assert tools == tools_before
    assert requests == requests_before


def test_invalid_tool_raises_value_error():
    with pytest.raises(ValueError):
        dispatch([], [make_tool(health="unknown")])
    with pytest.raises(ValueError):
        dispatch([], [make_tool(cost_cents=-1)])


def test_cli_invalid_input_exits_two(tmp_path):
    tools_path = tmp_path / "tools.json"
    requests_path = tmp_path / "requests.json"
    tools_path.write_text(
        '{"tools": [{"id": "broken"}]}', encoding="utf-8"
    )
    requests_path.write_text('{"requests": []}', encoding="utf-8")

    code = main(
        [
            "dispatch",
            "--tools",
            str(tools_path),
            "--requests",
            str(requests_path),
        ]
    )
    assert code == 2
