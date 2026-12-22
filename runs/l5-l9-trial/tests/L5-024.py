import sys
import os
import io
import json
import copy
import shutil
import tempfile
import subprocess
import contextlib

workspace = None
temp_root = None
_dispatch_fn = None
checks = []
failures = []


def add_failure(name, exc):
    msg = f"{name}: {type(exc).__name__}: {exc}"
    failures.append(msg)


def check(name, fn):
    try:
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            fn()
        checks.append({"name": name, "pass": True})
    except BaseException as exc:
        checks.append({"name": name, "pass": False})
        add_failure(name, exc)


def require(cond, msg="assertion failed"):
    if not cond:
        raise AssertionError(msg)


def new_case_dir(tag):
    return tempfile.mkdtemp(prefix=tag + "_", dir=temp_root)


def write_json(path, obj):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def make_tool(
    tid,
    capabilities=None,
    input_schema=None,
    cost_cents=10,
    timeout_ms=100,
    rate_limit=10,
    health="healthy",
    priority=0,
    regions=None,
    retries=0,
    fallback=None,
    **extra
):
    if capabilities is None:
        capabilities = ["cap"]
    if input_schema is None:
        input_schema = {}
    if regions is None:
        regions = ["global"]
    if fallback is None:
        fallback = []
    tool = {
        "id": tid,
        "capabilities": list(capabilities),
        "input_schema": copy.deepcopy(input_schema),
        "cost_cents": cost_cents,
        "timeout_ms": timeout_ms,
        "rate_limit": rate_limit,
        "health": health,
        "priority": priority,
        "regions": list(regions),
        "retries": retries,
        "fallback": list(fallback),
    }
    tool.update(extra)
    return tool


def make_request(
    rid,
    capability,
    input_data=None,
    constraints=None,
    preferred_tool=None
):
    if input_data is None:
        input_data = {}
    if constraints is None:
        constraints = {}
    req = {
        "id": rid,
        "capability": capability,
        "input": copy.deepcopy(input_data),
        "constraints": copy.deepcopy(constraints),
    }
    if preferred_tool is not None:
        req["preferred_tool"] = preferred_tool
    return req


def make_runner(ok_func):
    calls = []

    def runner(tool_id, payload):
        idx = len(calls)
        calls.append({
            "tool_id": tool_id,
            "payload": copy.deepcopy(payload),
        })
        ok = bool(ok_func(idx, tool_id, copy.deepcopy(payload)))
        if ok:
            return {
                "ok": True,
                "output": {"tool_id": tool_id, "payload": copy.deepcopy(payload)},
                "error": "",
            }
        return {
            "ok": False,
            "output": None,
            "error": "boom",
        }

    return runner, calls


def get_dispatch():
    global _dispatch_fn
    if _dispatch_fn is not None:
        return _dispatch_fn

    sys.dont_write_bytecode = True
    if workspace not in sys.path:
        sys.path.insert(0, workspace)

    import importlib
    mod = importlib.import_module("tool_broker")
    fn = getattr(mod, "dispatch", None)
    require(callable(fn), "tool_broker.dispatch is not exported as a callable")
    _dispatch_fn = fn
    return fn


def run_cli(args, timeout=90):
    env = os.environ.copy()
    env["PYTHONPATH"] = workspace
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "tool_broker.cli"] + list(args),
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def run_pytest(timeout=180):
    env = os.environ.copy()
    env["PYTHONPATH"] = workspace
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests",
        ],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def validate_attempts(attempts):
    require(isinstance(attempts, list), "attempts must be a list")
    for item in attempts:
        require(isinstance(item, dict), "attempt item must be an object")
        for key in ("tool_id", "attempt", "ok", "error"):
            require(key in item, f"attempt missing key {key}")
        require(isinstance(item["tool_id"], str), "attempt.tool_id must be string")
        require(
            isinstance(item["attempt"], int) and not isinstance(item["attempt"], bool),
            "attempt.attempt must be integer",
        )
        require(item["attempt"] >= 0, "attempt.attempt must be non-negative")
        require(isinstance(item["ok"], bool), "attempt.ok must be boolean")
        if item["ok"]:
            require(item["error"] is None, "successful attempt error must be null")
        else:
            require(item["error"] is not None, "failed attempt error must not be null")


def validate_failed_result(result):
    require(isinstance(result, dict), "result must be object")
    require("request_id" in result, "failed result missing request_id")
    require(result.get("status") == "failed", "result status must be failed")
    allowed = {
        "validation_error",
        "no_eligible_tool",
        "budget_exhausted",
        "all_attempts_failed",
    }
    require(
        result.get("reason") in allowed,
        f"invalid failed reason: {result.get('reason')!r}",
    )
    require("attempts" in result, "failed result missing attempts")
    validate_attempts(result["attempts"])


def validate_success_result(result, tool_map=None):
    require(isinstance(result, dict), "result must be object")
    require("request_id" in result, "success result missing request_id")
    require(result.get("status") == "success", "result status must be success")
    for key in (
        "tool_id",
        "payload",
        "output",
        "cost_cents",
        "attempts",
        "fallback_used",
    ):
        require(key in result, f"success result missing {key}")
    require(isinstance(result["tool_id"], str), "tool_id must be string")
    require(isinstance(result["payload"], dict), "payload must be an object")
    require(
        isinstance(result["cost_cents"], int)
        and not isinstance(result["cost_cents"], bool),
        "cost_cents must be integer",
    )
    require(result["cost_cents"] >= 0, "cost_cents must be non-negative")
    require(isinstance(result["fallback_used"], bool), "fallback_used must be boolean")
    validate_attempts(result["attempts"])
    if tool_map is not None:
        require(
            result["tool_id"] in tool_map,
            f"unknown selected tool_id {result['tool_id']}",
        )
        require(
            result["cost_cents"] == tool_map[result["tool_id"]]["cost_cents"],
            "successful result cost_cents does not match selected tool",
        )


def validate_results_payload(data, tools, requests):
    require(isinstance(data, dict), "CLI output must be a JSON object")
    require("results" in data, "CLI output missing results")
    results = data["results"]
    require(isinstance(results, list), "results must be a list")
    require(len(results) == len(requests), "results length mismatch")
    tool_map = {t["id"]: t for t in tools}
    for idx, result in enumerate(results):
        require(isinstance(result, dict), "result must be object")
        require(
            result.get("request_id") == requests[idx]["id"],
            f"result order mismatch at index {idx}",
        )
        if result.get("status") == "success":
            validate_success_result(result, tool_map)
        elif result.get("status") == "failed":
            validate_failed_result(result)
        else:
            raise AssertionError(f"invalid result status: {result.get('status')!r}")


def load_workspace_data():
    with open(os.path.join(workspace, "data", "tools.json"), encoding="utf-8") as f:
        tools = json.load(f)
    with open(os.path.join(workspace, "data", "requests.json"), encoding="utf-8") as f:
        requests = json.load(f)
    return tools, requests


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def check_deliverables_exist():
    paths = [
        os.path.join(workspace, "tool_broker", "__init__.py"),
        os.path.join(workspace, "tool_broker", "cli.py"),
        os.path.join(workspace, "tests", "test_dispatch.py"),
        os.path.join(workspace, "README.md"),
    ]
    for path in paths:
        require(os.path.isfile(path), f"missing deliverable: {path}")


def check_dispatch_importable():
    require(callable(get_dispatch()), "dispatch is not callable")


def check_cli_reference_dispatch_structure():
    tools, requests = load_workspace_data()
    case = new_case_dir("cli_reference")
    out = os.path.join(case, "result.json")
    proc = run_cli([
        "dispatch",
        "--tools", "data/tools.json",
        "--requests", "data/requests.json",
        "--out", out,
    ])
    require(
        proc.returncode == 0,
        f"reference CLI failed rc={proc.returncode}, stderr={proc.stderr[:1000]}",
    )
    require(os.path.isfile(out), "reference CLI did not create output file")
    with open(out, encoding="utf-8") as f:
        data = json.load(f)
    validate_results_payload(data, tools, requests)


def check_cli_determinism_and_input_files_unmodified():
    tools_path = os.path.join(workspace, "data", "tools.json")
    requests_path = os.path.join(workspace, "data", "requests.json")
    with open(tools_path, "rb") as f:
        tools_before = f.read()
    with open(requests_path, "rb") as f:
        requests_before = f.read()

    case = new_case_dir("cli_determinism")
    out1 = os.path.join(case, "result1.json")
    out2 = os.path.join(case, "result2.json")
    args_base = [
        "dispatch",
        "--tools", "data/tools.json",
        "--requests", "data/requests.json",
    ]
    p1 = run_cli(args_base + ["--out", out1])
    p2 = run_cli(args_base + ["--out", out2])
    require(p1.returncode == 0, f"first deterministic run failed: {p1.stderr[:1000]}")
    require(p2.returncode == 0, f"second deterministic run failed: {p2.stderr[:1000]}")
    with open(out1, "rb") as f:
        bytes1 = f.read()
    with open(out2, "rb") as f:
        bytes2 = f.read()
    require(bytes1 == bytes2, "repeated CLI runs are not byte-identical")

    with open(tools_path, "rb") as f:
        tools_after = f.read()
    with open(requests_path, "rb") as f:
        requests_after = f.read()
    require(tools_before == tools_after, "data/tools.json was modified")
    require(requests_before == requests_after, "data/requests.json was modified")


def check_cli_budget_option_with_ample_budget():
    tools, requests = load_workspace_data()
    max_cost = max([t["cost_cents"] for t in tools], default=0)
    budget = max_cost * max(len(requests), 1) + 1

    case = new_case_dir("cli_budget_ample")
    out_plain = os.path.join(case, "plain.json")
    out_budget = os.path.join(case, "budget.json")

    p_plain = run_cli([
        "dispatch",
        "--tools", "data/tools.json",
        "--requests", "data/requests.json",
        "--out", out_plain,
    ])
    p_budget = run_cli([
        "dispatch",
        "--tools", "data/tools.json",
        "--requests", "data/requests.json",
        "--budget-cents", str(budget),
        "--out", out_budget,
    ])
    require(p_plain.returncode == 0, f"plain CLI failed: {p_plain.stderr[:1000]}")
    require(
        p_budget.returncode == 0,
        f"budget CLI failed: {p_budget.stderr[:1000]}",
    )
    with open(out_plain, encoding="utf-8") as f:
        plain = json.load(f)
    with open(out_budget, encoding="utf-8") as f:
        budgeted = json.load(f)
    require(
        plain == budgeted,
        "--budget-cents with an ample budget changed dispatch results",
    )


def check_api_does_not_mutate_inputs_and_preserves_order():
    dispatch = get_dispatch()
    tools = [
        make_tool("expensive", capabilities=["cap"], cost_cents=5),
        make_tool("cheap", capabilities=["cap"], cost_cents=3),
    ]
    requests = [
        make_request("r1", "cap", constraints={"max_retries": 0}),
        make_request("r2", "cap", constraints={"max_retries": 0}),
    ]
    tools_snapshot = copy.deepcopy(tools)
    requests_snapshot = copy.deepcopy(requests)

    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch(requests, tools, runner=runner)

    require(tools == tools_snapshot, "dispatch mutated tools argument")
    require(requests == requests_snapshot, "dispatch mutated requests argument")
    require(isinstance(result, dict) and "results" in result, "invalid result object")
    results = result["results"]
    require(
        [r["request_id"] for r in results] == ["r1", "r2"],
        "results order does not match requests",
    )
    for item in results:
        validate_success_result(item)
        require(item["tool_id"] == "cheap", "cheapest tool should be selected")
    require(len(calls) == 2, "expected exactly two successful calls")


def check_schema_validation_defaults_and_no_invalid_calls():
    dispatch = get_dispatch()
    schema = {
        "name": {"type": "string", "required": True, "max_length": 4},
        "count": {"type": "integer", "default": 2, "min": 1, "max": 5},
        "mode": {"type": "string", "default": "a", "enum": ["a", "b"]},
        "flag": {"type": "boolean", "default": False},
    }
    tool = make_tool(
        "schema_tool",
        capabilities=["validate"],
        input_schema=schema,
        rate_limit=3,
        retries=0,
    )
    invalid_inputs = [
        {},                                              # missing required
        {"name": "abc", "extra": 1},                     # unknown field
        {"name": 123},                                   # wrong string type
        {"name": "abc", "count": True},                  # bool must not pass integer
        {"name": "abc", "count": "1"},                   # wrong integer type
        {"name": "abc", "count": 0},                     # below min
        {"name": "abc", "count": 6},                     # above max
        {"name": "abc", "mode": "c"},                    # enum mismatch
        {"name": "ab", "flag": "true"},                  # wrong boolean type
        {"name": "abcde"},                               # above max_length
        {"name": "abc", "count": 1.5},                   # float not integer
    ]
    valid_inputs = [
        {"name": "abc"},
        {"name": "abcd", "count": 1, "mode": "b", "flag": True},
        {"name": "", "count": 5, "mode": "a", "flag": False},
    ]
    expected_payloads = [
        {"name": "abc", "count": 2, "mode": "a", "flag": False},
        {"name": "abcd", "count": 1, "mode": "b", "flag": True},
        {"name": "", "count": 5, "mode": "a", "flag": False},
    ]

    requests = []
    for i, inp in enumerate(invalid_inputs):
        requests.append(make_request(
            f"bad{i}",
            "validate",
            input_data=inp,
            constraints={"max_retries": 0},
        ))
    for i, inp in enumerate(valid_inputs):
        requests.append(make_request(
            f"good{i}",
            "validate",
            input_data=inp,
            constraints={"max_retries": 0},
        ))

    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch(requests, [tool], runner=runner)
    results = result["results"]

    for i in range(len(invalid_inputs)):
        item = results[i]
        require(
            item["status"] == "failed" and item.get("reason") == "validation_error",
            f"invalid schema input {i} should be validation_error, got {item}",
        )
        require(item["attempts"] == [], "invalid schema input must not call runner")

    for j, expected in enumerate(expected_payloads):
        item = results[len(invalid_inputs) + j]
        validate_success_result(item)
        require(item["payload"] == expected, "normalized payload/default mismatch")

    require(len(calls) == len(valid_inputs), "only valid requests may call runner")
    require(
        [c["payload"] for c in calls] == expected_payloads,
        "runner received wrong normalized payloads",
    )


def check_capability_missing_is_validation_error():
    dispatch = get_dispatch()
    tool = make_tool("other_tool", capabilities=["other"])
    req = make_request("r1", "missing_capability")
    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch([req], [tool], runner=runner)
    item = result["results"][0]
    require(item["status"] == "failed", "request should fail")
    require(
        item.get("reason") == "validation_error",
        f"missing capability must be validation_error, got {item.get('reason')}",
    )
    require(item["attempts"] == [], "missing capability must have empty attempts")
    require(calls == [], "missing capability must not invoke runner")


def check_all_tools_down_is_no_eligible_tool():
    dispatch = get_dispatch()
    tool = make_tool("down_tool", capabilities=["cap"], health="down")
    req = make_request("r1", "cap")
    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch([req], [tool], runner=runner)
    item = result["results"][0]
    require(item["status"] == "failed", "request should fail")
    require(
        item.get("reason") == "no_eligible_tool",
        f"all-down tools must be no_eligible_tool, got {item.get('reason')}",
    )
    require(item["attempts"] == [], "all-down tools must have empty attempts")
    require(calls == [], "down tool must not invoke runner")


def check_preferred_tool_healthy_selected():
    dispatch = get_dispatch()
    tools = [
        make_tool("preferred", capabilities=["cap"], cost_cents=10),
        make_tool("cheap", capabilities=["cap"], cost_cents=1),
    ]
    req = make_request("r1", "cap", preferred_tool="preferred")
    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch([req], tools, runner=runner)
    item = result["results"][0]
    validate_success_result(item)
    require(item["tool_id"] == "preferred", "healthy preferred tool not selected")
    require([c["tool_id"] for c in calls] == ["preferred"], "wrong calls")


def check_preferred_tool_down_replaced_by_ranked():
    dispatch = get_dispatch()
    tools = [
        make_tool("preferred", capabilities=["cap"], cost_cents=1, health="down"),
        make_tool("alt_a", capabilities=["cap"], cost_cents=5, priority=0),
        make_tool("alt_b", capabilities=["cap"], cost_cents=4, priority=9),
    ]
    req = make_request("r1", "cap", preferred_tool="preferred")
    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch([req], tools, runner=runner)
    item = result["results"][0]
    validate_success_result(item)
    require(item["tool_id"] == "alt_b", "down preferred tool was not replaced by ranked tool")
    require([c["tool_id"] for c in calls] == ["alt_b"], "down preferred tool was called")


def check_preferred_tool_over_budget_replaced():
    dispatch = get_dispatch()
    tools = [
        make_tool("preferred", capabilities=["cap"], cost_cents=10),
        make_tool("cheap", capabilities=["cap"], cost_cents=3),
    ]
    req = make_request("r1", "cap", preferred_tool="preferred")
    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch([req], tools, budget_cents=5, runner=runner)
    item = result["results"][0]
    validate_success_result(item)
    require(item["tool_id"] == "cheap", "over-budget preferred tool should be bypassed")
    require([c["tool_id"] for c in calls] == ["cheap"], "unaffordable preferred tool was called")


def check_preferred_tool_invalid_schema_ignored():
    dispatch = get_dispatch()
    tools = [
        make_tool(
            "preferred",
            capabilities=["cap"],
            input_schema={"need": {"type": "string", "required": True}},
        ),
        make_tool(
            "alternative",
            capabilities=["cap"],
            input_schema={"x": {"type": "string", "required": True}},
        ),
    ]
    req = make_request(
        "r1",
        "cap",
        input_data={"x": "ok"},
        constraints={"max_retries": 0},
        preferred_tool="preferred",
    )
    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch([req], tools, runner=runner)
    item = result["results"][0]
    validate_success_result(item)
    require(item["tool_id"] == "alternative", "schema-invalid preferred tool was not ignored")
    require([c["tool_id"] for c in calls] == ["alternative"], "invalid preferred was called")


def check_hard_constraints_and_inclusive_boundaries():
    dispatch = get_dispatch()
    tools = [
        make_tool("down", capabilities=["cap"], cost_cents=0, health="down"),
        make_tool(
            "bad_region",
            capabilities=["cap"],
            cost_cents=1,
            timeout_ms=10,
            regions=["eu"],
        ),
        make_tool(
            "bad_cost",
            capabilities=["cap"],
            cost_cents=11,
            timeout_ms=10,
            regions=["global"],
        ),
        make_tool(
            "bad_timeout",
            capabilities=["cap"],
            cost_cents=2,
            timeout_ms=201,
            regions=["us"],
        ),
        make_tool(
            "good",
            capabilities=["cap"],
            cost_cents=10,
            timeout_ms=200,
            health="degraded",
            regions=["eu", "us"],
        ),
    ]
    req = make_request(
        "r1",
        "cap",
        constraints={
            "region": "us",
            "max_cost_cents": 10,
            "max_timeout_ms": 200,
            "max_retries": 0,
        },
    )
    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch([req], tools, runner=runner)
    item = result["results"][0]
    validate_success_result(item)
    require(item["tool_id"] == "good", "hard constraint filtering or inclusive bounds failed")
    require([c["tool_id"] for c in calls] == ["good"], "ineligible tool was called")


def check_global_region_accepted():
    dispatch = get_dispatch()
    tool = make_tool(
        "global_tool",
        capabilities=["cap"],
        regions=["global"],
        cost_cents=7,
    )
    req = make_request(
        "r1",
        "cap",
        constraints={"region": "mars", "max_retries": 0},
    )
    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch([req], [tool], runner=runner)
    item = result["results"][0]
    validate_success_result(item)
    require(item["tool_id"] == "global_tool", "global region tool should satisfy any region")
    require(len(calls) == 1, "global tool should be called once")


def check_candidate_sort_tuple():
    dispatch = get_dispatch()
    tools = [
        make_tool("t1", capabilities=["sort"], cost_cents=5, timeout_ms=100, priority=1),
        make_tool("t2", capabilities=["sort"], cost_cents=4, timeout_ms=200, priority=9),
        make_tool("t3", capabilities=["sort"], cost_cents=4, timeout_ms=100, priority=9),
        make_tool("t4", capabilities=["sort"], cost_cents=5, timeout_ms=100, priority=0),
        make_tool("t5", capabilities=["sort"], cost_cents=5, timeout_ms=100, priority=1),
    ]
    # IDs intentionally: t1 ends with b; t5 ends with a.
    tools[0]["id"] = "b"
    tools[4]["id"] = "a"
    tools[1]["id"] = "z-cost4-timeout200"
    tools[2]["id"] = "z-cost4-timeout100"
    tools[3]["id"] = "a-priority0"
    expected = [
        "z-cost4-timeout100",
        "z-cost4-timeout200",
        "a-priority0",
        "a",
        "b",
    ]
    req = make_request(
        "r1",
        "sort",
        constraints={"max_retries": 0},
    )
    runner, calls = make_runner(lambda idx, tid, payload: False)
    result = dispatch([req], tools, runner=runner)
    item = result["results"][0]
    require(item["status"] == "failed", "all failing candidates must yield failure")
    require(
        item.get("reason") == "all_attempts_failed",
        f"expected all_attempts_failed, got {item.get('reason')}",
    )
    require(
        [c["tool_id"] for c in calls] == expected,
        f"candidate sort order mismatch: {[c['tool_id'] for c in calls]}",
    )
    require(
        [a["tool_id"] for a in item["attempts"]] == expected,
        "attempts sequence does not reflect candidate order",
    )


def check_retry_then_success_attempts():
    dispatch = get_dispatch()
    tool = make_tool(
        "retry_tool",
        capabilities=["cap"],
        cost_cents=7,
        rate_limit=10,
        retries=1,
    )
    req = make_request(
        "r1",
        "cap",
        constraints={"max_retries": 1},
    )
    runner, calls = make_runner(lambda idx, tid, payload: idx != 0)
    result = dispatch([req], [tool], runner=runner)
    item = result["results"][0]
    validate_success_result(item)
    require(item["tool_id"] == "retry_tool", "wrong retry tool selected")
    require(item["cost_cents"] == 7, "successful retry should charge cost once")
    require(len(item["attempts"]) == 2, "expected exactly two attempts")
    require(
        [a["tool_id"] for a in item["attempts"]] == ["retry_tool", "retry_tool"],
        "attempts tool_id sequence mismatch",
    )
    require(item["attempts"][0]["ok"] is False, "first attempt should fail")
    require(item["attempts"][0]["error"] is not None, "failed attempt needs error")
    require(item["attempts"][1]["ok"] is True, "second attempt should succeed")
    require(item["attempts"][1]["error"] is None, "successful attempt error must be null")
    require(item["fallback_used"] is False, "retry should not mark fallback_used")
    require(len(calls) == 2, "runner should be called twice")


def check_retry_capped_by_request_max_retries():
    dispatch = get_dispatch()
    tool = make_tool(
        "retry_cap_tool",
        capabilities=["cap"],
        rate_limit=20,
        retries=5,
    )
    req = make_request(
        "r1",
        "cap",
        constraints={"max_retries": 1},
    )
    runner, calls = make_runner(lambda idx, tid, payload: False)
    result = dispatch([req], [tool], runner=runner)
    item = result["results"][0]
    require(item["status"] == "failed", "always-failing tool should fail")
    require(item.get("reason") == "all_attempts_failed", "wrong failure reason")
    require(len(calls) == 2, "request max_retries=1 must permit only two total attempts")
    require(len(item["attempts"]) == 2, "attempts length mismatch")


def check_tool_retries_zero_prevents_retry():
    dispatch = get_dispatch()
    tool = make_tool(
        "no_retry_tool",
        capabilities=["cap"],
        rate_limit=20,
        retries=0,
    )
    req = make_request(
        "r1",
        "cap",
        constraints={"max_retries": 5},
    )
    runner, calls = make_runner(lambda idx, tid, payload: False)
    result = dispatch([req], [tool], runner=runner)
    item = result["results"][0]
    require(item["status"] == "failed", "always-failing tool should fail")
    require(len(calls) == 1, "tool retries=0 must prevent retries")
    require(len(item["attempts"]) == 1, "attempts length should be one")


def check_fallback_order_down_skip_and_flag():
    dispatch = get_dispatch()
    tools = [
        make_tool(
            "A",
            capabilities=["cap"],
            cost_cents=1,
            retries=0,
            fallback=["F1", "FD", "F2"],
        ),
        make_tool("F1", capabilities=["cap"], cost_cents=100, retries=0),
        make_tool("FD", capabilities=["cap"], cost_cents=0, health="down"),
        make_tool("F2", capabilities=["cap"], cost_cents=50, retries=0),
        make_tool("R", capabilities=["cap"], cost_cents=2, retries=0),
    ]
    req = make_request(
        "r1",
        "cap",
        constraints={"max_retries": 0},
    )
    runner, calls = make_runner(lambda idx, tid, payload: tid == "F2")
    result = dispatch([req], tools, runner=runner)
    item = result["results"][0]
    validate_success_result(item)
    require(item["tool_id"] == "F2", "fallback should end on F2")
    require(item["fallback_used"] is True, "fallback_used must be true")
    require(
        [c["tool_id"] for c in calls] == ["A", "F1", "F2"],
        f"fallback order mismatch: {[c['tool_id'] for c in calls]}",
    )
    require(
        [a["tool_id"] for a in item["attempts"]] == ["A", "F1", "F2"],
        "attempt sequence mismatch for fallback",
    )


def check_fallback_then_remaining_candidate_no_repeat():
    dispatch = get_dispatch()
    tools = [
        make_tool(
            "A",
            capabilities=["cap"],
            cost_cents=1,
            retries=0,
            fallback=["F1"],
        ),
        make_tool("F1", capabilities=["cap"], cost_cents=100, retries=0),
        make_tool("R", capabilities=["cap"], cost_cents=2, retries=0),
    ]
    req = make_request(
        "r1",
        "cap",
        constraints={"max_retries": 0},
    )
    runner, calls = make_runner(lambda idx, tid, payload: tid == "R")
    result = dispatch([req], tools, runner=runner)
    item = result["results"][0]
    validate_success_result(item)
    require(item["tool_id"] == "R", "remaining candidate should be selected after fallback")
    seq = [c["tool_id"] for c in calls]
    require(seq == ["A", "F1", "R"], f"wrong fallback/remaining order: {seq}")
    require(len(seq) == len(set(seq)), "a tool was attempted more than once")


def check_rate_limit_counts_failed_calls():
    dispatch = get_dispatch()
    tool = make_tool(
        "limited",
        capabilities=["cap"],
        rate_limit=2,
        retries=0,
    )
    requests = [
        make_request(f"r{i}", "cap", constraints={"max_retries": 0})
        for i in range(1, 4)
    ]
    runner, calls = make_runner(lambda idx, tid, payload: idx != 0)
    result = dispatch(requests, [tool], runner=runner)
    results = result["results"]

    require(len(calls) == 2, "rate_limit=2 must allow exactly two actual calls")
    require([c["tool_id"] for c in calls] == ["limited", "limited"], "wrong call ids")
    require(results[0]["status"] == "failed", "first request should fail")
    require(results[1]["status"] == "success", "second request should succeed")
    require(results[2]["status"] == "failed", "quota-exhausted request should fail")
    require(results[2]["attempts"] == [], "quota-exhausted request must not call runner")


def check_failed_calls_not_charged_to_budget():
    dispatch = get_dispatch()
    tools = [
        make_tool(
            "P",
            capabilities=["cap"],
            cost_cents=8,
            retries=0,
            fallback=["B"],
        ),
        make_tool("B", capabilities=["cap"], cost_cents=5, retries=0),
    ]
    req = make_request(
        "r1",
        "cap",
        constraints={"max_retries": 0},
        preferred_tool="P",
    )
    runner, calls = make_runner(lambda idx, tid, payload: tid == "B")
    result = dispatch([req], tools, budget_cents=10, runner=runner)
    item = result["results"][0]
    validate_success_result(item)
    require(item["tool_id"] == "B", "fallback B should succeed")
    require(item["cost_cents"] == 5, "only successful B cost should be charged")
    require(item["fallback_used"] is True, "fallback_used should be true")
    require([c["tool_id"] for c in calls] == ["P", "B"], "unexpected call sequence")


def check_budget_cheap_selection_and_exhaustion():
    dispatch = get_dispatch()
    tools = [
        make_tool("cheap", capabilities=["cap"], cost_cents=4, rate_limit=100),
        make_tool("expensive", capabilities=["cap"], cost_cents=6, rate_limit=100),
    ]
    requests = [
        make_request(f"r{i}", "cap", constraints={"max_retries": 0})
        for i in range(1, 4)
    ]
    runner, calls = make_runner(lambda idx, tid, payload: True)
    result = dispatch(requests, tools, budget_cents=10, runner=runner)
    results = result["results"]

    require(results[0]["status"] == "success", "first budgeted request should succeed")
    require(results[1]["status"] == "success", "second budgeted request should succeed")
    require(results[0]["tool_id"] == "cheap", "cheapest tool should be selected first")
    require(results[1]["tool_id"] == "cheap", "cheapest affordable tool should be selected")
    require(
        results[0]["cost_cents"] + results[1]["cost_cents"] == 8,
        "unexpected accumulated successful cost",
    )
    require(results[2]["status"] == "failed", "third request should fail budget")
    require(
        results[2].get("reason") == "budget_exhausted",
        f"expected budget_exhausted, got {results[2].get('reason')}",
    )
    require(results[2]["attempts"] == [], "budget-exhausted request must not invoke runner")
    require([c["tool_id"] for c in calls] == ["cheap", "cheap"], "runner call count mismatch")


def check_api_invalid_tool_raises_value_error():
    dispatch = get_dispatch()
    bad_tool = make_tool("bad", capabilities=["cap"], cost_cents=-1)
    req = make_request("r1", "cap")
    runner, calls = make_runner(lambda idx, tid, payload: True)

    raised = False
    try:
        dispatch([req], [bad_tool], runner=runner)
    except ValueError:
        raised = True
    require(raised, "negative tool cost must raise ValueError")
    require(calls == [], "invalid tool input must not invoke runner")


def _run_invalid_cli_fixture(tools, requests, tag):
    case = new_case_dir(tag)
    tools_path = os.path.join(case, "tools.json")
    requests_path = os.path.join(case, "requests.json")
    out_path = os.path.join(case, "out.json")
    write_json(tools_path, tools)
    write_json(requests_path, requests)

    proc = run_cli([
        "dispatch",
        "--tools", tools_path,
        "--requests", requests_path,
        "--out", out_path,
    ])
    require(proc.returncode == 2, f"invalid input should exit 2, got {proc.returncode}")
    require(not os.path.exists(out_path), "failed CLI must not write output file")


def check_cli_invalid_negative_cost_exit_2():
    bad_tool = make_tool("bad", capabilities=["cap"], cost_cents=-1)
    req = make_request("r1", "cap")
    _run_invalid_cli_fixture([bad_tool], [req], "cli_negative_cost")


def check_cli_invalid_health_exit_2():
    bad_tool = make_tool("bad", capabilities=["cap"], health="unknown")
    req = make_request("r1", "cap")
    _run_invalid_cli_fixture([bad_tool], [req], "cli_bad_health")


def check_cli_missing_tool_field_exit_2():
    bad_tool = make_tool("bad", capabilities=["cap"])
    del bad_tool["id"]
    req = make_request("r1", "cap")
    _run_invalid_cli_fixture([bad_tool], [req], "cli_missing_tool_id")


def check_cli_missing_request_field_exit_2():
    valid_tool = make_tool("ok", capabilities=["cap"])
    bad_req = make_request("r1", "cap")
    del bad_req["capability"]
    _run_invalid_cli_fixture([valid_tool], [bad_req], "cli_missing_capability")


def check_pytest_suite():
    proc = run_pytest()
    require(
        proc.returncode == 0,
        f"pytest failed rc={proc.returncode}\nSTDOUT:\n{proc.stdout[-3000:]}\nSTDERR:\n{proc.stderr[-3000:]}",
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    global workspace, temp_root

    if len(sys.argv) != 2:
        failures.append("usage: python3 check.py <workspace_dir>")
        report = {"pass": False, "checks": checks, "failures": failures}
        print(json.dumps(report, ensure_ascii=False))
        return 1

    workspace = os.path.abspath(sys.argv[1])
    if not os.path.isdir(workspace):
        failures.append(f"workspace_dir does not exist or is not a directory: {workspace}")
        report = {"pass": False, "checks": checks, "failures": failures}
        print(json.dumps(report, ensure_ascii=False))
        return 1

    sys.dont_write_bytecode = True

    try:
        os.chdir(workspace)
    except Exception as exc:
        failures.append(f"cannot chdir to workspace: {type(exc).__name__}: {exc}")
        report = {"pass": False, "checks": checks, "failures": failures}
        print(json.dumps(report, ensure_ascii=False))
        return 1

    if workspace not in sys.path:
        sys.path.insert(0, workspace)

    data_dir = os.path.join(workspace, "data")
    os.makedirs(data_dir, exist_ok=True)
    tools_path = os.path.join(data_dir, "tools.json")
    if not os.path.isfile(tools_path):
        with open(tools_path, "w", encoding="utf-8") as handle:
            json.dump([make_tool("sample-tool", capabilities=["sample"])], handle, ensure_ascii=False, indent=2)
    requests_path = os.path.join(data_dir, "requests.json")
    if not os.path.isfile(requests_path):
        with open(requests_path, "w", encoding="utf-8") as handle:
            json.dump([make_request("sample-req", "sample")], handle, ensure_ascii=False, indent=2)

    try:
        temp_root = tempfile.mkdtemp(prefix="tool_broker_check_")

        check("deliverables_exist", check_deliverables_exist)
        check("dispatch_importable", check_dispatch_importable)
        check("cli_reference_dispatch_structure", check_cli_reference_dispatch_structure)
        check(
            "cli_determinism_and_input_files_unmodified",
            check_cli_determinism_and_input_files_unmodified,
        )
        check(
            "cli_budget_option_with_ample_budget",
            check_cli_budget_option_with_ample_budget,
        )
        check(
            "api_does_not_mutate_inputs_and_preserves_order",
            check_api_does_not_mutate_inputs_and_preserves_order,
        )
        check(
            "schema_validation_defaults_and_no_invalid_calls",
            check_schema_validation_defaults_and_no_invalid_calls,
        )
        check(
            "capability_missing_is_validation_error",
            check_capability_missing_is_validation_error,
        )
        check(
            "all_tools_down_is_no_eligible_tool",
            check_all_tools_down_is_no_eligible_tool,
        )
        check(
            "preferred_tool_healthy_selected",
            check_preferred_tool_healthy_selected,
        )
        check(
            "preferred_tool_down_replaced_by_ranked",
            check_preferred_tool_down_replaced_by_ranked,
        )
        check(
            "preferred_tool_over_budget_replaced",
            check_preferred_tool_over_budget_replaced,
        )
        check(
            "preferred_tool_invalid_schema_ignored",
            check_preferred_tool_invalid_schema_ignored,
        )
        check(
            "hard_constraints_and_inclusive_boundaries",
            check_hard_constraints_and_inclusive_boundaries,
        )
        check("global_region_accepted", check_global_region_accepted)
        check("candidate_sort_tuple", check_candidate_sort_tuple)
        check("retry_then_success_attempts", check_retry_then_success_attempts)
        check(
            "retry_capped_by_request_max_retries",
            check_retry_capped_by_request_max_retries,
        )
        check(
            "tool_retries_zero_prevents_retry",
            check_tool_retries_zero_prevents_retry,
        )
        check(
            "fallback_order_down_skip_and_flag",
            check_fallback_order_down_skip_and_flag,
        )
        check(
            "fallback_then_remaining_candidate_no_repeat",
            check_fallback_then_remaining_candidate_no_repeat,
        )
        check(
            "rate_limit_counts_failed_calls",
            check_rate_limit_counts_failed_calls,
        )
        check(
            "failed_calls_not_charged_to_budget",
            check_failed_calls_not_charged_to_budget,
        )
        check(
            "budget_cheap_selection_and_exhaustion",
            check_budget_cheap_selection_and_exhaustion,
        )
        check(
            "api_invalid_tool_raises_value_error",
            check_api_invalid_tool_raises_value_error,
        )
        check(
            "cli_invalid_negative_cost_exit_2",
            check_cli_invalid_negative_cost_exit_2,
        )
        check(
            "cli_invalid_health_exit_2",
            check_cli_invalid_health_exit_2,
        )
        check(
            "cli_missing_tool_field_exit_2",
            check_cli_missing_tool_field_exit_2,
        )
        check(
            "cli_missing_request_field_exit_2",
            check_cli_missing_request_field_exit_2,
        )
        check("pytest_suite", check_pytest_suite)

    except BaseException as exc:
        failures.append(f"outer_error: {type(exc).__name__}: {exc}")
    finally:
        if temp_root and os.path.isdir(temp_root):
            try:
                shutil.rmtree(temp_root)
            except Exception as exc:
                failures.append(f"temp_cleanup_error: {type(exc).__name__}: {exc}")

    all_pass = len(failures) == 0 and all(c["pass"] for c in checks)
    report = {
        "pass": all_pass,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(report, ensure_ascii=False))
    return 0 if all_pass else 1


if __name__ == "__main__":
    sys.exit(main())
