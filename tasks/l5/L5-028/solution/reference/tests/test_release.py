from __future__ import annotations

import copy

from release_orchestrator import plan_release


def make_repos():
    return [
        {"repo": "repo-a", "allowed_tools": ["seed", "deploy", "rollback"]},
        {"repo": "repo-b", "allowed_tools": ["deploy", "rollback"]},
    ]


def make_runner(runner_id="runner-1", **overrides):
    runner = {
        "id": runner_id,
        "tools": ["seed", "deploy", "rollback"],
        "environments": ["prod"],
        "regions": ["us-east"],
        "secret_scopes": ["repo-a", "repo-b"],
        "max_parallel": 1,
        "cost_cents_per_min": 10,
        "online": True,
    }
    runner.update(overrides)
    return runner


def make_approver(approver_id="approver-1", **overrides):
    approver = {
        "id": approver_id,
        "scopes": ["repo-a", "repo-b"],
        "can_approve": ["low", "medium", "high"],
        "on_call": True,
        "max_pending": 3,
        "current_pending": 0,
    }
    approver.update(overrides)
    return approver


def make_step(step_id, **overrides):
    step = {
        "id": step_id,
        "repo": "repo-a",
        "action": "deploy",
        "tool_candidates": ["deploy"],
        "rollback_tool_candidates": ["rollback"],
        "estimated_minutes": 5,
        "depends_on": [],
        "needs_lock": "",
    }
    step.update(overrides)
    return step


def make_release(steps, **overrides):
    release = {
        "release_id": "release-1",
        "environment": "prod",
        "region": "us-east",
        "change_risk": "medium",
        "requires_approval": False,
        "freeze_window": False,
        "steps": steps,
    }
    release.update(overrides)
    return release


def test_runner_selection_prefers_earlier_finish_over_cheaper_runner():
    repos = make_repos()
    expensive_fast = make_runner(
        "fast-expensive",
        tools=["deploy"],
        cost_cents_per_min=100,
    )
    cheap_occupied = make_runner(
        "slow-cheap",
        tools=["seed", "deploy"],
        cost_cents_per_min=1,
    )
    steps = [
        make_step(
            "seed-step",
            tool_candidates=["seed"],
            rollback_tool_candidates=["rollback"],
            estimated_minutes=3,
        ),
        make_step(
            "deploy-step",
            tool_candidates=["deploy"],
            estimated_minutes=5,
        ),
    ]

    result = plan_release(
        repos,
        [expensive_fast, cheap_occupied],
        make_release(steps),
        [],
    )

    assert result["status"] == "ready"
    deploy = next(item for item in result["steps"] if item["step_id"] == "deploy-step")
    assert deploy["runner_id"] == "fast-expensive"
    assert deploy["start_minute"] == 0
    assert deploy["end_minute"] == 5
    assert deploy["cost_cents"] == 500


def test_tool_preference_order_and_cost():
    repos = [{"repo": "repo-a", "allowed_tools": ["tool-1", "tool-2"]}]
    runner = make_runner(tools=["tool-1", "tool-2"], cost_cents_per_min=7)
    step = make_step(
        "step-1",
        tool_candidates=["tool-1", "tool-2"],
        rollback_tool_candidates=[],
        estimated_minutes=4,
    )

    result = plan_release(
        repos,
        [runner],
        make_release([step]),
        [],
    )

    assert result["status"] == "ready"
    assert result["steps"][0]["tool"] == "tool-1"
    assert result["steps"][0]["cost_cents"] == 28


def test_runner_parallel_limit_and_locks_and_dependencies():
    repos = make_repos()
    runner_one = make_runner("runner-1", max_parallel=2)
    runner_two = make_runner("runner-2", max_parallel=1)

    steps = [
        make_step("s1", estimated_minutes=5),
        make_step("s2", estimated_minutes=5),
        make_step("s3", estimated_minutes=5),
        make_step(
            "s4",
            estimated_minutes=2,
            depends_on=["s1"],
        ),
    ]

    result = plan_release(
        repos,
        [runner_one, runner_two],
        make_release(steps),
        [],
    )

    by_id = {item["step_id"]: item for item in result["steps"]}
    assert result["status"] == "ready"
    assert by_id["s1"]["start_minute"] == 0
    assert by_id["s2"]["start_minute"] == 0
    assert by_id["s3"]["start_minute"] == 0
    assert by_id["s3"]["runner_id"] == "runner-2"
    assert by_id["s4"]["start_minute"] >= by_id["s1"]["end_minute"]

    lock_steps = [
        make_step("l1", needs_lock="db", estimated_minutes=4),
        make_step("l2", needs_lock="db", estimated_minutes=4),
    ]
    lock_result = plan_release(
        repos,
        [make_runner("r1", max_parallel=2), make_runner("r2", max_parallel=2)],
        make_release(lock_steps),
        [],
    )
    lock_by_id = {item["step_id"]: item for item in lock_result["steps"]}
    assert lock_by_id["l2"]["start_minute"] >= lock_by_id["l1"]["end_minute"]


def test_freeze_window_unknown_repo_cycle_and_approval_selection():
    repos = make_repos()
    runners = [make_runner()]
    basic_steps = [make_step("s1")]

    frozen = plan_release(
        repos,
        runners,
        make_release(basic_steps, freeze_window=True),
        [],
    )
    assert frozen["status"] == "blocked"
    assert frozen["reason"] == "freeze_window"

    unknown = plan_release(
        repos,
        runners,
        make_release([make_step("s1", repo="missing")]),
        [],
    )
    assert unknown["status"] == "blocked"
    assert unknown["reason"] == "unknown_repo"

    cycle_steps = [
        make_step("a", depends_on=["b"]),
        make_step("b", depends_on=["a"]),
    ]
    cycle = plan_release(repos, runners, make_release(cycle_steps), [])
    assert cycle["status"] == "blocked"
    assert cycle["reason"] == "dependency_cycle"

    approvers = [
        make_approver("z", current_pending=1),
        make_approver("a", current_pending=1),
        make_approver("busy", current_pending=3),
        make_approver("partial", scopes=["repo-a"]),
        make_approver("offcall", on_call=False),
        make_approver("low-only", can_approve=["low"]),
    ]
    approved = plan_release(
        repos,
        runners,
        make_release(
            [make_step("s1", repo="repo-a"), make_step("s2", repo="repo-b")],
            requires_approval=True,
            change_risk="high",
        ),
        approvers,
    )
    assert approved["status"] == "ready"
    assert approved["approval"] == {"required": True, "approver_id": "a"}

    denied = plan_release(
        repos,
        runners,
        make_release(
            [make_step("s1", repo="repo-a"), make_step("s2", repo="repo-b")],
            requires_approval=True,
            change_risk="high",
        ),
        [make_approver("partial", scopes=["repo-a"])],
    )
    assert denied["status"] == "blocked"
    assert denied["reason"] == "no_approver"


def test_rollback_reverse_order_runner_selection_and_unavailable():
    repos = make_repos()
    cheap_rollback = make_runner(
        "cheap-rollback",
        tools=["seed", "deploy", "rollback"],
        cost_cents_per_min=1,
    )
    expensive_rollback = make_runner(
        "expensive-rollback",
        tools=["seed", "deploy", "rollback"],
        cost_cents_per_min=99,
        max_parallel=2,
    )
    steps = [
        make_step("first", estimated_minutes=3),
        make_step("second", estimated_minutes=2),
        make_step(
            "no-rollback",
            estimated_minutes=1,
            rollback_tool_candidates=[],
        ),
    ]

    result = plan_release(
        repos,
        [cheap_rollback, expensive_rollback],
        make_release(steps),
        [],
    )

    assert result["status"] == "ready"
    assert [item["step_id"] for item in result["rollback"]] == [
        "first",
        "second",
        "no-rollback",
    ]
    assert result["rollback"][2]["status"] == "unavailable"
    assert result["rollback"][2]["reason"] == "no_eligible_runner"
    assert result["rollback"][1]["runner_id"] == "cheap-rollback"
    assert result["rollback"][1]["status"] == "ready"


def test_inputs_are_not_mutated_and_invalid_duration_raises():
    repos = make_repos()
    runners = [make_runner()]
    release = make_release([make_step("s1")])
    approvers = [make_approver()]

    repos_before = copy.deepcopy(repos)
    runners_before = copy.deepcopy(runners)
    release_before = copy.deepcopy(release)
    approvers_before = copy.deepcopy(approvers)

    plan_release(repos, runners, release, approvers)

    assert repos == repos_before
    assert runners == runners_before
    assert release == release_before
    assert approvers == approvers_before

    invalid_release = make_release([make_step("bad", estimated_minutes=0)])
    try:
        plan_release(repos, runners, invalid_release, approvers)
    except ValueError:
        pass
    else:
        raise AssertionError("invalid duration should raise ValueError")
