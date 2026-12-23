from copy import deepcopy

from agent_router import route_tasks


def _agent(
    agent_id,
    skills,
    tools,
    cost=1,
    latency=10,
    max_tasks=1,
    online=True,
):
    return {
        "id": agent_id,
        "skills": list(skills),
        "tools": list(tools),
        "cost_per_task": cost,
        "latency_ms": latency,
        "max_tasks": max_tasks,
        "online": online,
    }


def _task(
    task_id,
    required_skills,
    required_tools,
    priority=1,
    max_cost=100,
    max_latency_ms=1000,
):
    return {
        "id": task_id,
        "required_skills": list(required_skills),
        "required_tools": list(required_tools),
        "priority": priority,
        "max_cost": max_cost,
        "max_latency_ms": max_latency_ms,
    }


def test_capacity_cost_priority_and_reason():
    agents = [
        _agent("a1", ["sql"], ["db"], cost=4, latency=1000, max_tasks=1),
        _agent("a2", ["sql"], ["db"], cost=3, latency=2000, max_tasks=1),
        _agent(
            "a3",
            ["sql"],
            ["db"],
            cost=5,
            latency=500,
            max_tasks=2,
            online=False,
        ),
    ]
    tasks = [
        _task("t1", ["sql"], ["db"], priority=1, max_latency_ms=3000),
        _task("t2", ["sql"], ["db"], priority=2, max_latency_ms=3000),
        _task("t3", ["sql"], ["db"], priority=3, max_latency_ms=3000),
    ]

    result = route_tasks(agents, tasks)

    assert [item["task_id"] for item in result["assignments"]] == ["t1", "t2"]
    assert [item["agent_id"] for item in result["assignments"]] == ["a2", "a1"]
    assert result["assignments"][0]["tools"] == ["db"]
    assert result["unassigned"] == [
        {"task_id": "t3", "reason": "capacity_exhausted"}
    ]


def test_hard_constraints_and_unassigned_reasons():
    agents = [
        _agent("base", ["sql"], ["db"], cost=5, latency=100, max_tasks=2),
        _agent(
            "offline",
            ["off"],
            ["only"],
            cost=1,
            latency=1,
            max_tasks=2,
            online=False,
        ),
        _agent("cap", ["cap"], ["cap-tool"], cost=1, latency=10, max_tasks=1),
    ]
    tasks = [
        _task("missing_skill", ["sql", "python"], ["db"]),
        _task("missing_tool", ["sql"], ["db", "shell"]),
        _task("over_cost", ["sql"], ["db"], max_cost=4),
        _task("over_latency", ["sql"], ["db"], max_latency_ms=99),
        _task("is_offline", ["off"], ["only"]),
        _task("cap_1", ["cap"], ["cap-tool"]),
        _task("cap_2", ["cap"], ["cap-tool"]),
    ]

    result = route_tasks(agents, tasks)

    assert result["assignments"] == [
        {
            "task_id": "cap_1",
            "agent_id": "cap",
            "tools": ["cap-tool"],
            "estimated_cost": 1,
            "estimated_latency_ms": 10,
        }
    ]

    reasons = {item["task_id"]: item["reason"] for item in result["unassigned"]}
    for task_id in (
        "missing_skill",
        "missing_tool",
        "over_cost",
        "over_latency",
        "is_offline",
    ):
        assert reasons[task_id] == "no_capable_agent"
    assert reasons["cap_2"] == "capacity_exhausted"


def test_tie_break_cost_latency_id_and_input_order():
    agents = [
        _agent("z-cost", ["g1"], [], cost=2, latency=1000),
        _agent("a-lat", ["g1"], [], cost=3, latency=1),
        _agent("z-id", ["g2"], [], cost=1, latency=5),
        _agent("a-id", ["g2"], [], cost=1, latency=5),
        _agent("a-latency-id", ["g3"], [], cost=1, latency=8),
        _agent("z-latency-id", ["g3"], [], cost=1, latency=3),
    ]
    tasks = [
        _task("cost_first", ["g1"], [], max_latency_ms=2000),
        _task("id_tie", ["g2"], []),
        _task("latency_tie", ["g3"], []),
    ]

    result = route_tasks(agents, tasks)
    assigned = {item["task_id"]: item["agent_id"] for item in result["assignments"]}

    assert assigned["cost_first"] == "z-cost"
    assert assigned["id_tie"] == "a-id"
    assert assigned["latency_tie"] == "z-latency-id"
    assert [item["task_id"] for item in result["assignments"]] == [
        "cost_first",
        "id_tie",
        "latency_tie",
    ]


def test_equal_priority_keeps_input_order():
    agents = [_agent("only", ["x"], [], max_tasks=1)]
    tasks = [
        _task("first", ["x"], [], priority=1),
        _task("second", ["x"], [], priority=1),
    ]

    result = route_tasks(agents, tasks)

    assert [item["task_id"] for item in result["assignments"]] == ["first"]
    assert result["unassigned"] == [
        {"task_id": "second", "reason": "capacity_exhausted"}
    ]


def test_inputs_are_not_mutated_and_repeated_calls_match():
    agents = [
        _agent("a1", ["sql"], ["db"], cost=4, max_tasks=1),
        _agent("a2", ["sql"], ["db"], cost=3, max_tasks=1),
    ]
    tasks = [
        _task("t1", ["sql"], ["db"]),
        _task("t2", ["sql"], ["db"]),
    ]
    agents_before = deepcopy(agents)
    tasks_before = deepcopy(tasks)

    first = route_tasks(agents, tasks)
    second = route_tasks(agents, tasks)

    assert first == second
    assert agents == agents_before
    assert tasks == tasks_before
    assert first["assignments"][0]["tools"] is not tasks[0]["required_tools"]
