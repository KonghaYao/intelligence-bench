import copy
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout

sys.dont_write_bytecode = True

WORKSPACE = None
PLAN_FN = None
PLAN_IMPORT_ERROR = None
TMP_ROOT = None


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def make_repo(repo="r1", allowed_tools=None):
    return {
        "repo": repo,
        "allowed_tools": list(allowed_tools) if allowed_tools is not None else ["t1"],
    }


def make_runner(
    runner_id="runner1",
    tools=None,
    environments=None,
    regions=None,
    secret_scopes=None,
    max_parallel=1,
    cost=10,
    online=True,
):
    return {
        "id": runner_id,
        "tools": list(tools) if tools is not None else ["t1"],
        "environments": list(environments) if environments is not None else ["prod"],
        "regions": list(regions) if regions is not None else ["us"],
        "secret_scopes": list(secret_scopes) if secret_scopes is not None else ["r1"],
        "max_parallel": max_parallel,
        "cost_cents_per_min": cost,
        "online": online,
    }


def make_step(
    step_id,
    repo="r1",
    action="deploy",
    tool_candidates=None,
    rollback_tool_candidates=None,
    est=5,
    depends_on=None,
    needs_lock="",
):
    return {
        "id": step_id,
        "repo": repo,
        "action": action,
        "tool_candidates": list(tool_candidates) if tool_candidates is not None else ["t1"],
        "rollback_tool_candidates": (
            list(rollback_tool_candidates)
            if rollback_tool_candidates is not None
            else ["t1"]
        ),
        "estimated_minutes": est,
        "depends_on": list(depends_on) if depends_on is not None else [],
        "needs_lock": needs_lock,
    }


def make_release(
    release_id="rel1",
    environment="prod",
    region="us",
    change_risk="low",
    requires_approval=False,
    freeze_window=False,
    steps=None,
):
    return {
        "release_id": release_id,
        "environment": environment,
        "region": region,
        "change_risk": change_risk,
        "requires_approval": requires_approval,
        "freeze_window": freeze_window,
        "steps": list(steps) if steps is not None else [],
    }


def make_approver(
    approver_id="ap1",
    scopes=None,
    can_approve=None,
    on_call=True,
    max_pending=5,
    current_pending=0,
):
    return {
        "id": approver_id,
        "scopes": list(scopes) if scopes is not None else ["r1"],
        "can_approve": list(can_approve) if can_approve is not None else ["low", "medium", "high"],
        "on_call": on_call,
        "max_pending": max_pending,
        "current_pending": current_pending,
    }


def call_plan(repos, runners, release, approvers):
    if PLAN_FN is None:
        raise AssertionError("release_orchestrator.plan_release is unavailable: %s" % PLAN_IMPORT_ERROR)
    return PLAN_FN(repos, runners, release, approvers)


def validate_plan(plan, expected_release_id=None):
    assert isinstance(plan, dict), "plan must be a dict"
    required_top = {
        "release_id",
        "status",
        "reason",
        "approval",
        "steps",
        "rollback",
        "unscheduled",
        "total_cost_cents",
    }
    missing = required_top - set(plan.keys())
    assert not missing, "missing top-level fields: %s" % sorted(missing)

    if expected_release_id is not None:
        assert plan["release_id"] == expected_release_id, (
            "release_id mismatch: %r != %r" % (plan["release_id"], expected_release_id)
        )

    assert plan["status"] in ("ready", "partial", "blocked"), "invalid status"
    assert plan["reason"] is None or isinstance(plan["reason"], str), "invalid reason"
    if plan["status"] == "blocked":
        assert isinstance(plan["reason"], str) and plan["reason"], "blocked plan needs reason"

    approval = plan["approval"]
    assert isinstance(approval, dict), "approval must be an object"
    assert "required" in approval and isinstance(approval["required"], bool), "invalid approval.required"
    assert "approver_id" in approval, "missing approval.approver_id"
    assert approval["approver_id"] is None or isinstance(approval["approver_id"], str), (
        "invalid approval.approver_id"
    )

    steps = plan["steps"]
    assert isinstance(steps, list), "steps must be a list"
    for item in steps:
        assert isinstance(item, dict), "step entry must be an object"
        for key in (
            "step_id",
            "runner_id",
            "tool",
            "start_minute",
            "end_minute",
            "cost_cents",
            "lock",
        ):
            assert key in item, "step entry missing %s" % key
        assert isinstance(item["step_id"], str)
        assert isinstance(item["runner_id"], str)
        assert isinstance(item["tool"], str)
        assert is_int(item["start_minute"])
        assert is_int(item["end_minute"])
        assert is_int(item["cost_cents"])
        assert item["start_minute"] >= 0
        assert item["end_minute"] >= item["start_minute"]
        assert item["lock"] is None or isinstance(item["lock"], str)

    rollback = plan["rollback"]
    assert isinstance(rollback, list), "rollback must be a list"
    for item in rollback:
        assert isinstance(item, dict), "rollback entry must be an object"
        for key in ("step_id", "tool", "runner_id", "status", "reason"):
            assert key in item, "rollback entry missing %s" % key
        assert isinstance(item["step_id"], str)
        assert item["tool"] is None or isinstance(item["tool"], str)
        assert item["runner_id"] is None or isinstance(item["runner_id"], str)
        assert item["status"] in ("ready", "unavailable")
        assert item["reason"] is None or isinstance(item["reason"], str)

    unscheduled = plan["unscheduled"]
    assert isinstance(unscheduled, list), "unscheduled must be a list"
    for item in unscheduled:
        assert isinstance(item, dict), "unscheduled entry must be an object"
        assert "step_id" in item and isinstance(item["step_id"], str)
        assert "reason" in item and isinstance(item["reason"], str)

    assert is_int(plan["total_cost_cents"]), "total_cost_cents must be an integer"


def write_json(directory, filename, data):
    path = os.path.join(directory, filename)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
    return path


def run_cli(args, timeout=60):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "release_orchestrator.cli"] + list(args),
        cwd=str(WORKSPACE),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def steps_by_id(plan):
    result = {}
    for item in plan["steps"]:
        key = item["step_id"]
        assert key not in result, "duplicate scheduled step %s" % key
        result[key] = item
    return result


def check_import():
    assert PLAN_FN is not None, "failed to import release_orchestrator: %s" % PLAN_IMPORT_ERROR
    assert callable(PLAN_FN), "plan_release must be callable"


def check_cli_basic_and_determinism():
    out1 = os.path.join(TMP_ROOT, "cli_plan_1.json")
    out2 = os.path.join(TMP_ROOT, "cli_plan_2.json")

    args1 = [
        "plan",
        "--repos",
        "data/repos.json",
        "--runners",
        "data/runners.json",
        "--release",
        "data/release.json",
        "--approvers",
        "data/approvers.json",
        "--out",
        out1,
    ]
    proc1 = run_cli(args1)
    assert proc1.returncode == 0, (
        "CLI exited %d; stderr=%r" % (proc1.returncode, proc1.stderr[-1000:])
    )
    assert os.path.isfile(out1), "CLI did not write --out file"
    with open(out1, "r", encoding="utf-8") as handle:
        plan1 = json.load(handle)
    validate_plan(plan1)

    args2 = list(args1)
    args2[-1] = out2
    proc2 = run_cli(args2)
    assert proc2.returncode == 0, (
        "second CLI run exited %d; stderr=%r" % (proc2.returncode, proc2.stderr[-1000:])
    )
    assert os.path.isfile(out2), "second CLI run did not write output"
    with open(out1, "rb") as handle1:
        bytes1 = handle1.read()
    with open(out2, "rb") as handle2:
        bytes2 = handle2.read()
    assert bytes1 == bytes2, "repeated CLI runs were not byte-identical"


def check_cli_invalid_json():
    bad_release = os.path.join(TMP_ROOT, "bad_release.json")
    with open(bad_release, "w", encoding="utf-8") as handle:
        handle.write("{ this is not valid json")
    out_path = os.path.join(TMP_ROOT, "must_not_exist_after_error.json")
    if os.path.exists(out_path):
        os.unlink(out_path)

    proc = run_cli(
        [
            "plan",
            "--repos",
            "data/repos.json",
            "--runners",
            "data/runners.json",
            "--release",
            bad_release,
            "--approvers",
            "data/approvers.json",
            "--out",
            out_path,
        ]
    )
    assert proc.returncode == 2, "invalid JSON must exit with code 2, got %d" % proc.returncode
    assert not os.path.exists(out_path), "failed CLI run must not create output file"


def check_api_immutability_and_determinism():
    repos = [make_repo("r1", ["t1"])]
    runners = [make_runner("r1", ["t1"], max_parallel=2, cost=3)]
    approvers = [
        make_approver(
            "ap1",
            scopes=["r1"],
            can_approve=["low"],
            current_pending=0,
            max_pending=2,
        )
    ]
    release = make_release(
        release_id="immutable-rel",
        change_risk="low",
        requires_approval=True,
        steps=[make_step("s1", est=4)],
    )

    repos_copy = copy.deepcopy(repos)
    runners_copy = copy.deepcopy(runners)
    release_copy = copy.deepcopy(release)
    approvers_copy = copy.deepcopy(approvers)

    plan1 = call_plan(repos, runners, release, approvers)
    validate_plan(plan1, "immutable-rel")

    assert repos == repos_copy, "repos input was mutated"
    assert runners == runners_copy, "runners input was mutated"
    assert release == release_copy, "release input was mutated"
    assert approvers == approvers_copy, "approvers input was mutated"

    plan2 = call_plan(repos, runners, release, approvers)
    assert plan1 == plan2, "plan_release is not deterministic"
    assert repos == repos_copy
    assert runners == runners_copy
    assert release == release_copy
    assert approvers == approvers_copy


def check_api_invalid_config_valueerror():
    repos = [make_repo("r1", ["t1"])]
    runners = [make_runner("r1", ["t1"])]
    approvers = [make_approver("ap1")]
    bad_release = []

    try:
        call_plan(repos, runners, bad_release, approvers)
    except ValueError:
        return
    except Exception as exc:
        raise AssertionError(
            "invalid configuration raised %s instead of ValueError: %s"
            % (type(exc).__name__, exc)
        )
    raise AssertionError("invalid configuration did not raise ValueError")


def check_runner_eligibility_and_tool_intersection():
    repos = [
        make_repo("r1", ["t1"]),
        make_repo("r2", ["allowed"]),
    ]
    runners = [
        make_runner("a_offline", ["t1"], cost=1, online=False),
        make_runner("b_wrong_env", ["t1"], environments=["dev"], cost=1),
        make_runner("c_wrong_region", ["t1"], regions=["eu"], cost=1),
        make_runner("d_wrong_scope", ["t1"], secret_scopes=["r2"], cost=1),
        make_runner("e_wrong_tool", ["other"], cost=1),
        make_runner(
            "z_global_valid",
            ["t1"],
            environments=["prod"],
            regions=["global"],
            secret_scopes=["r1"],
            cost=50,
            online=True,
        ),
        make_runner(
            "r2_runner",
            ["forbidden_by_repo", "allowed"],
            environments=["prod"],
            regions=["us"],
            secret_scopes=["r2"],
            cost=9,
        ),
    ]
    release = make_release(
        release_id="elig-rel",
        steps=[
            make_step("s1", repo="r1", tool_candidates=["t1"], est=3),
            make_step(
                "s2",
                repo="r2",
                tool_candidates=["forbidden_by_repo", "allowed"],
                est=2,
            ),
        ],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "elig-rel")
    assert plan["status"] == "ready", "eligible runners should make release ready"
    scheduled = steps_by_id(plan)
    assert scheduled["s1"]["runner_id"] == "z_global_valid", (
        "global-region eligible runner should be selected after rejecting ineligible runners"
    )
    assert scheduled["s1"]["tool"] == "t1"
    assert scheduled["s2"]["tool"] == "allowed", (
        "tool must be allowed by repo and step candidates and runner"
    )
    assert scheduled["s2"]["runner_id"] == "r2_runner"


def check_selection_earlier_end_before_cost():
    repos = [make_repo("r1", ["t1"])]
    runners = [
        make_runner("cheap", ["t1"], max_parallel=1, cost=1),
        make_runner("expensive", ["t1"], max_parallel=1, cost=100),
    ]
    release = make_release(
        release_id="select-rel",
        steps=[
            make_step("s1", tool_candidates=["t1"], est=10),
            make_step("s2", tool_candidates=["t1"], est=5),
        ],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "select-rel")
    assert plan["status"] == "ready"
    scheduled = steps_by_id(plan)

    assert scheduled["s1"]["runner_id"] == "cheap"
    assert scheduled["s1"]["start_minute"] == 0
    assert scheduled["s1"]["end_minute"] == 10
    assert scheduled["s1"]["cost_cents"] == 10

    assert scheduled["s2"]["runner_id"] == "expensive", (
        "s2 must choose the runner that finishes earlier even though it is more expensive"
    )
    assert scheduled["s2"]["start_minute"] == 0
    assert scheduled["s2"]["end_minute"] == 5
    assert scheduled["s2"]["cost_cents"] == 500

    assert plan["total_cost_cents"] == 510


def check_tool_candidate_preference_and_cost():
    repos = [make_repo("r1", ["pref", "alt"])]
    runners = [
        make_runner("runner1", ["pref", "alt"], cost=7),
    ]
    release = make_release(
        release_id="tool-rel",
        steps=[
            make_step(
                "s1",
                tool_candidates=["pref", "alt"],
                rollback_tool_candidates=["pref", "alt"],
                est=6,
            )
        ],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "tool-rel")
    assert plan["status"] == "ready"
    item = steps_by_id(plan)["s1"]
    assert item["tool"] == "pref", "earlier tool_candidates entry must win on the same runner"
    assert item["start_minute"] == 0
    assert item["end_minute"] == 6
    assert item["cost_cents"] == 6 * 7
    assert item["lock"] is None, "empty needs_lock must be emitted as null"


def check_global_lock_exclusion():
    repos = [make_repo("r1", ["t1"])]
    runners = [
        make_runner("ra", ["t1"], max_parallel=1, cost=5),
        make_runner("rb", ["t1"], max_parallel=1, cost=5),
    ]
    release = make_release(
        release_id="lock-rel",
        steps=[
            make_step("s1", est=5, needs_lock="shared-lock"),
            make_step("s2", est=5, needs_lock="shared-lock"),
        ],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "lock-rel")
    assert plan["status"] == "ready"
    scheduled = steps_by_id(plan)
    first = scheduled["s1"]
    second = scheduled["s2"]

    assert first["lock"] == "shared-lock"
    assert second["lock"] == "shared-lock"
    assert first["start_minute"] == 0
    assert first["end_minute"] == 5
    assert second["start_minute"] == 5, (
        "the same lock must be exclusive even when another runner is available"
    )
    assert second["end_minute"] == 10
    assert first["end_minute"] <= second["start_minute"]


def check_runner_max_parallel_one():
    repos = [make_repo("r1", ["t1"])]
    runners = [make_runner("r1", ["t1"], max_parallel=1, cost=4)]
    release = make_release(
        release_id="mp1-rel",
        steps=[
            make_step("s1", est=4),
            make_step("s2", est=4),
        ],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "mp1-rel")
    assert plan["status"] == "ready"
    scheduled = steps_by_id(plan)
    assert scheduled["s1"]["start_minute"] == 0
    assert scheduled["s1"]["end_minute"] == 4
    assert scheduled["s2"]["start_minute"] == 4
    assert scheduled["s2"]["end_minute"] == 8
    assert scheduled["s1"]["end_minute"] <= scheduled["s2"]["start_minute"]


def check_runner_max_parallel_two():
    repos = [make_repo("r1", ["t1"])]
    runners = [make_runner("r1", ["t1"], max_parallel=2, cost=3)]
    release = make_release(
        release_id="mp2-rel",
        steps=[
            make_step("s1", est=5),
            make_step("s2", est=5),
            make_step("s3", est=5),
        ],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "mp2-rel")
    assert plan["status"] == "ready"
    scheduled = steps_by_id(plan)

    assert scheduled["s1"]["start_minute"] == 0
    assert scheduled["s2"]["start_minute"] == 0
    assert scheduled["s1"]["end_minute"] == 5
    assert scheduled["s2"]["end_minute"] == 5
    assert scheduled["s3"]["start_minute"] == 5, (
        "a third overlapping step must not be placed when max_parallel is 2"
    )
    assert scheduled["s3"]["end_minute"] == 10

    assert [item["step_id"] for item in plan["steps"]] == ["s1", "s2", "s3"], (
        "steps with equal start must preserve release input order"
    )


def check_dependency_after_max_dependency_end():
    repos = [make_repo("r1", ["t1"])]
    runners = [make_runner("r1", ["t1"], max_parallel=3, cost=2)]
    release = make_release(
        release_id="dep-rel",
        steps=[
            make_step("sB", est=2, depends_on=["sA", "sC"]),
            make_step("sA", est=5),
            make_step("sC", est=8),
        ],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "dep-rel")
    assert plan["status"] == "ready"
    scheduled = steps_by_id(plan)

    assert scheduled["sA"]["start_minute"] == 0
    assert scheduled["sA"]["end_minute"] == 5
    assert scheduled["sC"]["start_minute"] == 0
    assert scheduled["sC"]["end_minute"] == 8
    max_end = max(scheduled["sA"]["end_minute"], scheduled["sC"]["end_minute"])
    assert scheduled["sB"]["start_minute"] >= max_end
    assert scheduled["sB"]["start_minute"] == 8


def check_gate_freeze_window():
    repos = [make_repo("r1", ["t1"])]
    runners = [make_runner("r1", ["t1"])]
    release = make_release(
        release_id="freeze-rel",
        freeze_window=True,
        steps=[make_step("s1")],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "freeze-rel")
    assert plan["status"] == "blocked"
    assert plan["reason"] == "freeze_window"


def check_gate_unknown_repo():
    repos = [make_repo("r1", ["t1"])]
    runners = [make_runner("r1", ["t1"])]
    release = make_release(
        release_id="unknown-repo-rel",
        steps=[make_step("s1", repo="ghost")],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "unknown-repo-rel")
    assert plan["status"] == "blocked"
    assert plan["reason"] == "unknown_repo"


def check_gate_missing_release_field():
    repos = [make_repo("r1", ["t1"])]
    runners = [make_runner("r1", ["t1"])]
    release = make_release(
        release_id="missing-field-rel",
        steps=[make_step("s1")],
    )
    release.pop("environment")
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "missing-field-rel")
    assert plan["status"] == "blocked"
    assert plan["reason"] == "unknown_repo"


def check_gate_dependency_cycle():
    repos = [make_repo("r1", ["t1"])]
    runners = [make_runner("r1", ["t1"])]
    release = make_release(
        release_id="cycle-rel",
        steps=[
            make_step("sA", depends_on=["sB"]),
            make_step("sB", depends_on=["sA"]),
        ],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "cycle-rel")
    assert plan["status"] == "blocked"
    assert plan["reason"] == "dependency_cycle"


def check_gate_no_approver_conditions():
    repos = [make_repo("r1", ["t1"]), make_repo("r2", ["t1"])]
    runners = [
        make_runner(
            "r1",
            ["t1"],
            secret_scopes=["r1", "r2"],
            max_parallel=2,
        )
    ]
    release = make_release(
        release_id="approval-gate-rel",
        change_risk="medium",
        requires_approval=True,
        steps=[
            make_step("s1", repo="r1"),
            make_step("s2", repo="r2"),
        ],
    )

    cases = [
        (
            "scope does not cover all repos",
            [
                make_approver(
                    "ap_scope",
                    scopes=["r1"],
                    can_approve=["medium"],
                    on_call=True,
                    current_pending=0,
                    max_pending=5,
                )
            ],
        ),
        (
            "risk is not approved",
            [
                make_approver(
                    "ap_risk",
                    scopes=["r1", "r2"],
                    can_approve=["low"],
                    on_call=True,
                    current_pending=0,
                    max_pending=5,
                )
            ],
        ),
        (
            "approver is not on call",
            [
                make_approver(
                    "ap_off",
                    scopes=["r1", "r2"],
                    can_approve=["medium"],
                    on_call=False,
                    current_pending=0,
                    max_pending=5,
                )
            ],
        ),
        (
            "approver is at capacity",
            [
                make_approver(
                    "ap_full",
                    scopes=["r1", "r2"],
                    can_approve=["medium"],
                    on_call=True,
                    current_pending=5,
                    max_pending=5,
                )
            ],
        ),
    ]

    for description, approvers in cases:
        plan = call_plan(repos, runners, copy.deepcopy(release), approvers)
        validate_plan(plan, "approval-gate-rel")
        assert plan["status"] == "blocked", description + ": expected blocked"
        assert plan["reason"] == "no_approver", (
            description + ": expected reason no_approver, got %r" % plan["reason"]
        )


def check_gate_approver_selection():
    repos = [make_repo("r1", ["t1"]), make_repo("r2", ["t1"])]
    runners = [
        make_runner(
            "r1",
            ["t1"],
            secret_scopes=["r1", "r2"],
            max_parallel=2,
        )
    ]
    approvers = [
        make_approver(
            "zero_wrong_scope",
            scopes=["r1"],
            can_approve=["medium"],
            on_call=True,
            current_pending=0,
            max_pending=10,
        ),
        make_approver(
            "b_pending_one",
            scopes=["r1", "r2"],
            can_approve=["medium"],
            on_call=True,
            current_pending=1,
            max_pending=10,
        ),
        make_approver(
            "a_pending_one",
            scopes=["r1", "r2"],
            can_approve=["medium"],
            on_call=True,
            current_pending=1,
            max_pending=10,
        ),
        make_approver(
            "c_pending_two",
            scopes=["r1", "r2"],
            can_approve=["medium"],
            on_call=True,
            current_pending=2,
            max_pending=10,
        ),
        make_approver(
            "off_call_zero",
            scopes=["r1", "r2"],
            can_approve=["medium"],
            on_call=False,
            current_pending=0,
            max_pending=10,
        ),
    ]
    release = make_release(
        release_id="choose-approver-rel",
        change_risk="medium",
        requires_approval=True,
        steps=[
            make_step("s1", repo="r1"),
            make_step("s2", repo="r2"),
        ],
    )
    plan = call_plan(repos, runners, release, approvers)
    validate_plan(plan, "choose-approver-rel")
    assert plan["status"] != "blocked" or plan["reason"] != "no_approver"
    assert plan["approval"] == {"required": True, "approver_id": "a_pending_one"}


def check_approval_not_required():
    repos = [make_repo("r1", ["t1"])]
    runners = [make_runner("r1", ["t1"])]
    release = make_release(
        release_id="no-approval-rel",
        requires_approval=False,
        steps=[make_step("s1")],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "no-approval-rel")
    assert plan["approval"] == {"required": False, "approver_id": None}


def check_unscheduled_reasons_and_partial():
    repos = [make_repo("r1", ["oktool"])]
    runners = [make_runner("r1", ["oktool"], max_parallel=1, cost=2)]
    release = make_release(
        release_id="partial-rel",
        steps=[
            make_step(
                "s_dep",
                tool_candidates=["oktool"],
                est=3,
                depends_on=["s_bad"],
            ),
            make_step(
                "s_bad",
                tool_candidates=["missing_tool"],
                est=2,
            ),
            make_step(
                "s_good",
                tool_candidates=["oktool"],
                est=4,
            ),
        ],
    )
    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "partial-rel")
    assert plan["status"] == "partial", "unscheduled steps without blocking error must produce partial"
    scheduled = steps_by_id(plan)
    assert list(scheduled.keys()) == ["s_good"]
    assert scheduled["s_good"]["start_minute"] == 0
    assert scheduled["s_good"]["end_minute"] == 4
    assert plan["total_cost_cents"] == 8
    assert plan["unscheduled"] == [
        {"step_id": "s_dep", "reason": "dependency_failed"},
        {"step_id": "s_bad", "reason": "no_eligible_runner"},
    ], "unscheduled entries must preserve release input order with required reasons"
    assert [item["step_id"] for item in plan["rollback"]] == ["s_good"], (
        "rollback must only include successfully scheduled steps"
    )


def check_rollback_order_tools_runners_and_unavailable():
    repo_allowed = ["fwd", "rb_no_runner", "rb_offline", "rb_second", "rb_tie"]
    repos = [make_repo("r1", repo_allowed)]
    runners = [
        make_runner(
            "a_forward",
            ["fwd", "rb_tie", "bad_repo"],
            environments=["prod"],
            regions=["us"],
            secret_scopes=["r1"],
            max_parallel=2,
            cost=1,
            online=True,
        ),
        make_runner(
            "b_tie_expensive",
            ["rb_tie"],
            environments=["prod"],
            regions=["us"],
            secret_scopes=["r1"],
            max_parallel=1,
            cost=5,
            online=True,
        ),
        make_runner(
            "no_offline",
            ["rb_no_runner"],
            online=False,
        ),
        make_runner(
            "no_env",
            ["rb_no_runner"],
            environments=["dev"],
            online=True,
        ),
        make_runner(
            "no_region",
            ["rb_no_runner"],
            regions=["eu"],
            online=True,
        ),
        make_runner(
            "no_scope",
            ["rb_no_runner"],
            secret_scopes=["r2"],
            online=True,
        ),
        make_runner(
            "offline_rb",
            ["rb_offline"],
            online=False,
        ),
        make_runner(
            "a_second",
            ["rb_second"],
            environments=["prod"],
            regions=["us"],
            secret_scopes=["r1"],
            cost=7,
            online=True,
        ),
        make_runner(
            "z_second",
            ["rb_second"],
            environments=["prod"],
            regions=["us"],
            secret_scopes=["r1"],
            cost=7,
            online=True,
        ),
    ]
    release = make_release(
        release_id="rollback-rel",
        steps=[
            make_step(
                "s1",
                tool_candidates=["fwd"],
                rollback_tool_candidates=["bad_repo", "rb_no_runner", "rb_tie"],
                est=5,
            ),
            make_step(
                "s2",
                tool_candidates=["fwd"],
                rollback_tool_candidates=["rb_offline"],
                est=5,
            ),
            make_step(
                "s3",
                tool_candidates=["fwd"],
                rollback_tool_candidates=["rb_no_runner", "rb_second"],
                est=5,
            ),
        ],
    )

    plan = call_plan(repos, runners, release, [])
    validate_plan(plan, "rollback-rel")
    assert plan["status"] == "ready"
    assert plan["unscheduled"] == []
    assert plan["total_cost_cents"] == 15

    scheduled = steps_by_id(plan)
    assert scheduled["s1"]["start_minute"] == 0
    assert scheduled["s2"]["start_minute"] == 0
    assert scheduled["s3"]["start_minute"] == 5
    assert scheduled["s1"]["end_minute"] == 5
    assert scheduled["s2"]["end_minute"] == 5
    assert scheduled["s3"]["end_minute"] == 10

    rollback_ids = [item["step_id"] for item in plan["rollback"]]
    assert rollback_ids == ["s3", "s2", "s1"], (
        "rollback must be inverse completion order, tie-broken by start and input index descending"
    )

    rollback_map = {item["step_id"]: item for item in plan["rollback"]}
    rb1 = rollback_map["s1"]
    rb2 = rollback_map["s2"]
    rb3 = rollback_map["s3"]

    assert rb1["status"] == "ready"
    assert rb1["reason"] is None
    assert rb1["tool"] == "rb_tie", (
        "bad_repo must be skipped because it is not in repo.allowed_tools; "
        "rb_no_runner must be skipped because it has no eligible runner"
    )
    assert rb1["runner_id"] == "a_forward", (
        "rollback runner selection must not require a free time slot"
    )

    assert rb2["status"] == "unavailable"
    assert rb2["reason"] == "no_eligible_runner"
    assert rb2["tool"] is None
    assert rb2["runner_id"] is None

    assert rb3["status"] == "ready"
    assert rb3["reason"] is None
    assert rb3["tool"] == "rb_second"
    assert rb3["runner_id"] == "a_second", (
        "equal rollback runner costs must tie-break by runner id"
    )

    repo_allowed_set = set(repo_allowed)
    step_map = {step["id"]: step for step in release["steps"]}
    runner_map = {runner["id"]: runner for runner in runners}
    for item in (rb1, rb3):
        step = step_map[item["step_id"]]
        assert item["tool"] in repo_allowed_set
        assert item["tool"] in step["rollback_tool_candidates"]
        runner = runner_map[item["runner_id"]]
        assert runner["online"] is True
        assert release["environment"] in runner["environments"]
        assert release["region"] in runner["regions"] or "global" in runner["regions"]
        assert step["repo"] in runner["secret_scopes"]
        assert item["tool"] in runner["tools"]


def check_deliverable_files():
    readme = os.path.join(WORKSPACE, "README.md")
    test_file = os.path.join(WORKSPACE, "tests", "test_release.py")
    assert os.path.isfile(readme) and os.path.getsize(readme) > 0, "README.md missing or empty"
    assert os.path.isfile(test_file) and os.path.getsize(test_file) > 0, (
        "tests/test_release.py missing or empty"
    )


def check_pytest_suite():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTEST_ADDOPTS", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests",
        ],
        cwd=str(WORKSPACE),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, (
        "pytest failed with exit code %d\nstdout=%s\nstderr=%s"
        % (proc.returncode, proc.stdout[-2000:], proc.stderr[-2000:])
    )


def main():
    global WORKSPACE, PLAN_FN, PLAN_IMPORT_ERROR, TMP_ROOT

    if len(sys.argv) != 2:
        result = {
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    WORKSPACE = os.path.abspath(sys.argv[1])
    if not os.path.isdir(WORKSPACE):
        result = {
            "pass": False,
            "checks": [],
            "failures": ["workspace_dir does not exist or is not a directory: %s" % WORKSPACE],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    sys.path.insert(0, WORKSPACE)
    data_dir = os.path.join(WORKSPACE, "data")
    os.makedirs(data_dir, exist_ok=True)
    sample_data = {
        "repos.json": [make_repo("r1", ["t1"])],
        "runners.json": [make_runner("runner1", ["t1"], max_parallel=2, cost=3)],
        "release.json": make_release(
            release_id="rel1",
            steps=[make_step("s1", est=4)],
        ),
        "approvers.json": [make_approver("ap1", current_pending=0, max_pending=2)],
    }
    for filename, payload in sample_data.items():
        path = os.path.join(data_dir, filename)
        if not os.path.isfile(path):
            write_json(data_dir, filename, payload)
    try:
        sink = io.StringIO()
        with redirect_stdout(sink), redirect_stderr(sink):
            import release_orchestrator as release_orchestrator_module

        PLAN_FN = getattr(release_orchestrator_module, "plan_release", None)
    except Exception as exc:
        PLAN_IMPORT_ERROR = "%s: %s" % (type(exc).__name__, exc)
        PLAN_FN = None

    checks = []
    failures = []

    def run_check(name, function):
        try:
            function()
            checks.append({"name": name, "pass": True})
        except Exception as exc:
            checks.append({"name": name, "pass": False})
            message = "%s: %s: %s" % (name, type(exc).__name__, exc)
            failures.append(message)

    with tempfile.TemporaryDirectory(prefix="release_orchestrator_check_") as temp_dir:
        TMP_ROOT = temp_dir

        run_check("import_package_and_api", check_import)
        run_check("cli_basic_and_repeat_determinism", check_cli_basic_and_determinism)
        run_check("cli_invalid_json_exit2_no_output", check_cli_invalid_json)
        run_check("api_input_immutability_and_determinism", check_api_immutability_and_determinism)
        run_check("api_invalid_config_valueerror", check_api_invalid_config_valueerror)
        run_check(
            "runner_eligibility_and_tool_intersection",
            check_runner_eligibility_and_tool_intersection,
        )
        run_check("selection_earlier_end_before_cost", check_selection_earlier_end_before_cost)
        run_check(
            "tool_candidate_preference_and_cost",
            check_tool_candidate_preference_and_cost,
        )
        run_check("global_lock_exclusion", check_global_lock_exclusion)
        run_check("runner_max_parallel_one", check_runner_max_parallel_one)
        run_check("runner_max_parallel_two", check_runner_max_parallel_two)
        run_check(
            "dependency_after_max_dependency_end",
            check_dependency_after_max_dependency_end,
        )
        run_check("gate_freeze_window", check_gate_freeze_window)
        run_check("gate_unknown_repo", check_gate_unknown_repo)
        run_check("gate_missing_release_field", check_gate_missing_release_field)
        run_check("gate_dependency_cycle", check_gate_dependency_cycle)
        run_check("gate_no_approver_conditions", check_gate_no_approver_conditions)
        run_check("gate_approver_selection", check_gate_approver_selection)
        run_check("approval_not_required", check_approval_not_required)
        run_check("unscheduled_reasons_and_partial", check_unscheduled_reasons_and_partial)
        run_check(
            "rollback_order_tools_runners_and_unavailable",
            check_rollback_order_tools_runners_and_unavailable,
        )
        run_check("deliverable_files", check_deliverable_files)
        run_check("pytest_suite", check_pytest_suite)

    result = {
        "pass": len(failures) == 0,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if not failures else 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:
        fallback = {
            "pass": False,
            "checks": [],
            "failures": ["unhandled check.py error: %s: %s" % (type(exc).__name__, exc)],
        }
        print(json.dumps(fallback, ensure_ascii=False, separators=(",", ":")))
        exit_code = 1
    sys.exit(exit_code)
