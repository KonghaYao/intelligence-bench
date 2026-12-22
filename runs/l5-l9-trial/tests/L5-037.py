import contextlib
import copy
import importlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile


WORKSPACE = None
TEMP_ROOT = None
TicketRouter = None
CHECKS = []
FAILURES = []


def record_check(name, passed, failure=None):
    CHECKS.append({"name": name, "pass": bool(passed)})
    if not passed and failure is not None:
        FAILURES.append(f"{name}: {failure}")


def run_check(name, fn):
    try:
        fn()
        record_check(name, True)
    except Exception as exc:
        record_check(name, False, f"{type(exc).__name__}: {exc}")


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def agent_spec(agent_id, skills=None, capacity=2, online=True):
    if skills is None:
        skills = ["billing"]
    return {
        "id": agent_id,
        "skills": list(skills),
        "capacity": capacity,
        "online": online,
    }


def ticket_spec(
    ticket_id,
    group="billing",
    created_at="2024-01-01T00:00:00Z",
    messages=None,
    version=1,
    dispatch_count=0,
    status="open",
    assignee=None,
):
    if messages is None:
        messages = [{"seq": 1, "text": "hello"}]
    return {
        "id": ticket_id,
        "group": group,
        "created_at": created_at,
        "messages": copy.deepcopy(messages),
        "version": version,
        "dispatch_count": dispatch_count,
        "status": status,
        "assignee": assignee,
    }


def make_config(max_attempts=3, agents=None, tickets=None):
    if agents is None:
        agents = [agent_spec("a1"), agent_spec("a2")]
    if tickets is None:
        tickets = [ticket_spec("t1")]
    return {
        "max_dispatch_attempts": max_attempts,
        "agents": copy.deepcopy(agents),
        "tickets": copy.deepcopy(tickets),
    }


def make_router(max_attempts=3, agents=None, tickets=None):
    require(TicketRouter is not None, "TicketRouter is unavailable")
    return TicketRouter(make_config(max_attempts, agents, tickets))


def get_snapshot(router):
    snap = router.snapshot()
    require(isinstance(snap, dict), "snapshot() must return a dict")
    for key in ("tickets", "agents", "conflicts", "reassignments", "escalations", "merges"):
        require(key in snap, f"snapshot missing key {key!r}")
    require(isinstance(snap["tickets"], list), "snapshot.tickets must be a list")
    require(isinstance(snap["agents"], list), "snapshot.agents must be a list")
    return snap


def ticket_map(snap):
    result = {}
    for ticket in snap["tickets"]:
        require(isinstance(ticket, dict), "ticket snapshot entry must be a dict")
        require("id" in ticket, "ticket snapshot entry missing id")
        require(ticket["id"] not in result, f"duplicate ticket id {ticket['id']!r}")
        result[ticket["id"]] = ticket
    return result


def agent_map(snap):
    result = {}
    for agent in snap["agents"]:
        require(isinstance(agent, dict), "agent snapshot entry must be a dict")
        require("id" in agent, "agent snapshot entry missing id")
        require(agent["id"] not in result, f"duplicate agent id {agent['id']!r}")
        result[agent["id"]] = agent
    return result


def get_ticket(router, ticket_id):
    return ticket_map(get_snapshot(router))[ticket_id]


def get_agent(router, agent_id):
    return agent_map(get_snapshot(router))[agent_id]


def has_named_value(obj, key_name, expected):
    if isinstance(obj, dict):
        if key_name in obj and obj[key_name] == expected:
            return True
        return any(has_named_value(value, key_name, expected) for value in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(has_named_value(value, key_name, expected) for value in obj)
    return False


def has_string_token(obj, token):
    if isinstance(obj, str):
        return obj == token
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == token and bool(value):
                return True
            if has_string_token(value, token):
                return True
        return False
    if isinstance(obj, (list, tuple)):
        return any(has_string_token(value, token) for value in obj)
    return False


def contains_text(obj, needle):
    return needle.lower() in canonical_json(obj).lower()


def assert_result_dict(result, method_name):
    require(isinstance(result, dict), f"{method_name} must return dict, got {type(result).__name__}")


def assert_response_not_success(result, context):
    assert_result_dict(result, context)
    for key in ("success", "ok"):
        if key in result and result[key] is True:
            raise AssertionError(f"{context}: response incorrectly reports success")
    explicit_failure = any(result.get(key) is False for key in ("success", "ok"))
    status = result.get("status")
    if isinstance(status, str) and not explicit_failure:
        require(
            status.lower() not in ("success", "ok", "assigned", "claimed", "accepted"),
            f"{context}: response status incorrectly reports success ({status!r})",
        )


def assert_response_success_like(result, context):
    assert_result_dict(result, context)
    for key in ("success", "ok"):
        if key in result:
            require(bool(result[key]) is True, f"{context}: response reports failure")
    status = result.get("status")
    if isinstance(status, str):
        require(
            status.lower() not in ("failed", "error", "rejected", "conflict", "denied"),
            f"{context}: response status reports failure ({status!r})",
        )


def has_event(value):
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) > 0
    if isinstance(value, (int, float)):
        return value != 0
    return bool(value)


def message_pairs(messages):
    require(isinstance(messages, list), "messages must be a list")
    pairs = []
    for message in messages:
        if isinstance(message, dict):
            require("seq" in message and "text" in message, "message dict must contain seq and text")
            pairs.append((message["seq"], message["text"]))
        elif isinstance(message, (list, tuple)) and len(message) == 2:
            pairs.append((message[0], message[1]))
        else:
            raise AssertionError(f"unsupported message snapshot entry: {message!r}")
    return pairs


def check_import_and_constructor():
    require(TicketRouter is not None, "ticket_router.TicketRouter cannot be imported")
    require(callable(TicketRouter), "TicketRouter must be callable")
    router = TicketRouter(make_config())
    require(router is not None, "TicketRouter constructor returned None")
    snap = get_snapshot(router)
    require(isinstance(snap, dict), "constructor result does not expose snapshot()")


def check_snapshot_contract_and_sorting():
    require(TEMP_ROOT is not None, "temporary test directory unavailable")
    config = make_config(
        agents=[agent_spec("z-agent"), agent_spec("a-agent")],
        tickets=[ticket_spec("t2"), ticket_spec("t1")],
    )
    fixture_path = pathlib.Path(TEMP_ROOT) / "snapshot_fixture.json"
    fixture_path.write_text(json.dumps(config), encoding="utf-8")
    loaded_config = json.loads(fixture_path.read_text(encoding="utf-8"))
    router = TicketRouter(loaded_config)

    snap = get_snapshot(router)
    require([a["id"] for a in snap["agents"]] == ["a-agent", "z-agent"], "agents are not sorted by id")
    require([t["id"] for t in snap["tickets"]] == ["t1", "t2"], "tickets are not sorted by id")

    for agent in snap["agents"]:
        for field in ("id", "online", "capacity", "active_count"):
            require(field in agent, f"agent snapshot missing field {field}")
        require(agent["active_count"] == 0, "fresh agent active_count must be 0")

    for ticket in snap["tickets"]:
        for field in (
            "id",
            "status",
            "assignee",
            "version",
            "dispatch_count",
            "messages",
            "merged_into",
        ):
            require(field in ticket, f"ticket snapshot missing field {field}")
        require(ticket["status"] == "open", "fresh ticket status must be open")
        require(ticket["assignee"] is None, "fresh ticket assignee must be None")
        require(ticket["merged_into"] is None, "fresh unmerged ticket merged_into must be None")

    require(canonical_json(router.snapshot()) == canonical_json(router.snapshot()),
            "repeated snapshot() calls are not byte-deterministic")


def check_claim_conflict_winner_and_idempotency():
    router = make_router(
        agents=[agent_spec("a1"), agent_spec("a2")],
        tickets=[ticket_spec("t1", version=1, dispatch_count=0)],
    )

    first = router.claim("t1", "a1", 1)
    assert_response_success_like(first, "claim t1 by a1")
    snap = get_snapshot(router)
    t1 = ticket_map(snap)["t1"]
    agents = agent_map(snap)
    require(t1["assignee"] == "a1", "claim must assign ticket to a1")
    require(t1["version"] == 2, "successful claim must increment version once")
    require(t1["dispatch_count"] == 1, "successful claim must increment dispatch_count once")
    require(agents["a1"]["active_count"] == 1, "a1 active_count must become 1")
    require(agents["a2"]["active_count"] == 0, "a2 active_count must stay 0")

    before_loser = canonical_json(router.snapshot())
    loser = router.claim("t1", "a2", 2)
    assert_result_dict(loser, "claim by competing agent")
    assert_response_not_success(loser, "claim by competing agent")
    require(has_named_value(loser, "winner", "a1"), "competing claim must return winner=a1")
    after_loser = canonical_json(router.snapshot())
    require(before_loser == after_loser, "losing claim must not alter ticket or agent state")

    idem = router.claim("t1", "a1", 2)
    assert_result_dict(idem, "idempotent claim")
    assert_response_success_like(idem, "idempotent claim")
    t1_after = get_ticket(router, "t1")
    require(t1_after["assignee"] == "a1", "idempotent claim lost assignee")
    require(t1_after["version"] == 2, "idempotent self-claim must not increment version")
    require(t1_after["dispatch_count"] == 1, "idempotent self-claim must not increment dispatch_count")
    require(get_agent(router, "a1")["active_count"] == 1, "idempotent claim changed active_count")


def check_claim_retries_latest_on_open_unassigned_version_mismatch():
    router = make_router(
        agents=[agent_spec("a1", capacity=2)],
        tickets=[ticket_spec("t1", version=5, dispatch_count=0)],
    )

    result = router.claim("t1", "a1", 4)
    assert_result_dict(result, "claim version-conflict retry")
    require(
        has_named_value(result, "conflict_resolved", "retried_latest"),
        "version-conflict retry must return conflict_resolved='retried_latest'",
    )
    snap = get_snapshot(router)
    t1 = ticket_map(snap)["t1"]
    require(t1["assignee"] == "a1", "retried claim must assign ticket")
    require(t1["version"] == 6, "retried claim must increment latest version 5 to 6")
    require(t1["dispatch_count"] == 1, "retried claim must increment dispatch_count once")
    require(contains_text(snap["conflicts"], "version_mismatch"),
            "version mismatch conflict must be recorded in snapshot.conflicts")


def check_claim_eligibility_rejections():
    router = make_router(
        agents=[
            agent_spec("offline-agent", online=False, capacity=2),
            agent_spec("full-agent", capacity=1),
            agent_spec("wrong-skill", skills=["other"], capacity=2),
        ],
        tickets=[
            ticket_spec("t-offline", group="billing"),
            ticket_spec("t-cap-1", group="billing"),
            ticket_spec("t-cap-2", group="billing"),
            ticket_spec("t-skill", group="billing"),
            ticket_spec("t-escalated", group="billing", status="escalated", version=4, assignee=None),
        ],
        max_attempts=4,
    )

    before = canonical_json(router.snapshot())
    r1 = router.claim("t-offline", "offline-agent", 1)
    assert_response_not_success(r1, "offline agent claim")
    require(canonical_json(router.snapshot()) == before, "offline-agent failed claim changed state")

    r2 = router.claim("t-skill", "wrong-skill", 1)
    assert_response_not_success(r2, "unqualified skill claim")
    require(canonical_json(router.snapshot()) == before, "skill-mismatch failed claim changed state")

    claimed = router.claim("t-cap-1", "full-agent", 1)
    assert_response_success_like(claimed, "capacity setup claim")
    after_setup = get_snapshot(router)
    require(ticket_map(after_setup)["t-cap-1"]["assignee"] == "full-agent",
            "capacity setup claim failed")

    before_cap_fail = canonical_json(router.snapshot())
    r3 = router.claim("t-cap-2", "full-agent", 1)
    assert_response_not_success(r3, "over-capacity claim")
    require(canonical_json(router.snapshot()) == before_cap_fail,
            "over-capacity failed claim must not alter state")

    before_escalated = canonical_json(router.snapshot())
    r4 = router.claim("t-escalated", "wrong-skill", 4)
    assert_response_not_success(r4, "escalated-ticket claim")
    require(canonical_json(router.snapshot()) == before_escalated,
            "claim on escalated ticket must not alter state")


def check_transient_reassign_selection_rules():
    # Tie-breaking by lexicographic id among equally loaded eligible agents.
    agents_tie = [
        agent_spec("0cap", capacity=0),
        agent_spec("0off", online=False),
        agent_spec("0skill", skills=["other"]),
        agent_spec("a"),
        agent_spec("b"),
        agent_spec("cur"),
    ]
    router = make_router(
        max_attempts=5,
        agents=agents_tie,
        tickets=[ticket_spec("t0")],
    )
    claim = router.claim("t0", "cur", 1)
    assert_response_success_like(claim, "setup claim for tie test")

    failed = router.report_failure("t0", "cur", "transient", 2)
    assert_response_success_like(failed, "transient reassignment tie test")
    snap = get_snapshot(router)
    t0 = ticket_map(snap)["t0"]
    require(t0["assignee"] == "a", "reassignment must choose smallest id among equal-load eligible agents")
    require(t0["version"] == 3, "transient reassignment must increment version exactly once")
    require(t0["dispatch_count"] == 2, "transient reassignment must increment dispatch_count")
    agents = agent_map(snap)
    require(agents["cur"]["active_count"] == 0, "failed current agent must be released")
    require(agents["a"]["active_count"] == 1, "selected agent active_count must increase")
    require(contains_text(snap["reassignments"], "t0") or has_event(snap["reassignments"]),
            "reassignment must be recorded")

    # Lowest current load must beat lexicographic id.
    router2 = make_router(
        max_attempts=5,
        agents=[agent_spec("a", capacity=2), agent_spec("b", capacity=2), agent_spec("cur", capacity=2)],
        tickets=[ticket_spec("x"), ticket_spec("t0")],
    )
    assert_response_success_like(router2.claim("x", "a", 1), "load setup claim")
    assert_response_success_like(router2.claim("t0", "cur", 1), "target setup claim")

    failed2 = router2.report_failure("t0", "cur", "transient", 2)
    assert_response_success_like(failed2, "transient reassignment load test")
    t0_2 = get_ticket(router2, "t0")
    require(t0_2["assignee"] == "b", "reassignment must choose minimum active_count agent")
    require(t0_2["version"] == 3, "load-based reassignment version must increment once")
    require(t0_2["dispatch_count"] == 2, "load-based reassignment dispatch_count must increment once")


def check_transient_reassign_falls_back_to_original_agent():
    router = make_router(
        max_attempts=4,
        agents=[agent_spec("a1", capacity=2)],
        tickets=[ticket_spec("t1")],
    )
    assert_response_success_like(router.claim("t1", "a1", 1), "claim before transient failure")
    result = router.report_failure("t1", "a1", "transient", 2)
    assert_response_success_like(result, "transient fallback to original agent")

    snap = get_snapshot(router)
    t1 = ticket_map(snap)["t1"]
    require(t1["assignee"] == "a1", "when no other agent exists, original eligible agent may be reassigned")
    require(t1["version"] == 3, "fallback reassignment must increment version exactly once")
    require(t1["dispatch_count"] == 2, "fallback reassignment must increment dispatch_count")
    require(t1["status"] != "escalated", "fallback below limit must not escalate")
    require(agent_map(snap)["a1"]["active_count"] == 1, "fallback agent active_count must remain 1")


def check_transient_reaches_attempt_limit_and_escalates():
    router = make_router(
        max_attempts=2,
        agents=[agent_spec("a1", capacity=2), agent_spec("a2", capacity=2)],
        tickets=[ticket_spec("t1")],
    )
    assert_response_success_like(router.claim("t1", "a1", 1), "limit setup claim")
    r1 = router.report_failure("t1", "a1", "transient", 2)
    assert_response_success_like(r1, "first transient reassignment")
    t_mid = get_ticket(router, "t1")
    require(t_mid["assignee"] == "a2", "first reassignment should move to a2")
    require(t_mid["dispatch_count"] == 2, "first reassignment should reach dispatch limit 2")
    require(t_mid["version"] == 3, "first reassignment must increment version once")

    r2 = router.report_failure("t1", "a2", "transient", 3)
    assert_response_success_like(r2, "failure at dispatch limit")
    snap = get_snapshot(router)
    t_end = ticket_map(snap)["t1"]
    require(t_end["status"] == "escalated", "ticket at dispatch limit must escalate")
    require(t_end["assignee"] is None, "escalated ticket must have no assignee")
    require(t_end["version"] == 4, "escalation must increment version exactly once")
    require(t_end["dispatch_count"] == 2, "escalation must not add a dispatch")
    agents = agent_map(snap)
    require(agents["a2"]["active_count"] == 0, "escalation must release current agent")
    require(has_event(snap["escalations"]), "escalation must be recorded")

    before_claim = canonical_json(router.snapshot())
    blocked = router.claim("t1", "a1", 4)
    assert_response_not_success(blocked, "claim escalated ticket")
    require(canonical_json(router.snapshot()) == before_claim, "claim on escalated ticket changed state")


def check_failure_authorization_and_version_conflicts():
    router = make_router(
        max_attempts=4,
        agents=[agent_spec("a1", capacity=2), agent_spec("a2", capacity=2)],
        tickets=[ticket_spec("t1")],
    )
    assert_response_success_like(router.claim("t1", "a1", 1), "claim before unauthorized failure")
    before = get_snapshot(router)
    base_ticket = ticket_map(before)["t1"]
    base_conflicts = canonical_json(before["conflicts"])

    r_non_assignee = router.report_failure("t1", "a2", "transient", 2)
    assert_response_not_success(r_non_assignee, "report_failure by non-assignee")
    after_non_assignee = get_snapshot(router)
    t_after = ticket_map(after_non_assignee)["t1"]
    for field in ("status", "assignee", "version", "dispatch_count"):
        require(t_after[field] == base_ticket[field],
                f"non-assignee failure changed ticket field {field}")
    require(agent_map(after_non_assignee)["a1"]["active_count"] == 1,
            "non-assignee failure changed current agent active_count")
    require(agent_map(after_non_assignee)["a2"]["active_count"] == 0,
            "non-assignee failure changed other agent active_count")
    require(canonical_json(after_non_assignee["conflicts"]) != base_conflicts,
            "non-assignee failure must record a conflict")

    conflicts_before_wrong_version = canonical_json(after_non_assignee["conflicts"])
    r_wrong_version = router.report_failure("t1", "a1", "transient", 1)
    assert_response_not_success(r_wrong_version, "report_failure with wrong version")
    after_wrong_version = get_snapshot(router)
    t_after2 = ticket_map(after_wrong_version)["t1"]
    for field in ("status", "assignee", "version", "dispatch_count"):
        require(t_after2[field] == base_ticket[field],
                f"wrong-version failure changed ticket field {field}")
    require(agent_map(after_wrong_version)["a1"]["active_count"] == 1,
            "wrong-version failure changed current agent active_count")
    require(canonical_json(after_wrong_version["conflicts"]) != conflicts_before_wrong_version,
            "wrong-version failure must record a conflict")


def check_permanent_failure_escalates_without_reassignment():
    router = make_router(
        max_attempts=5,
        agents=[agent_spec("a1", capacity=2), agent_spec("a2", capacity=2)],
        tickets=[ticket_spec("t1")],
    )
    assert_response_success_like(router.claim("t1", "a1", 1), "claim before permanent failure")
    before = get_snapshot(router)
    before_reassignments = canonical_json(before["reassignments"])

    result = router.report_failure("t1", "a1", "permanent", 2)
    assert_response_success_like(result, "permanent failure")
    snap = get_snapshot(router)
    t1 = ticket_map(snap)["t1"]
    require(t1["status"] == "escalated", "permanent failure must immediately escalate")
    require(t1["assignee"] is None, "permanent failure must release assignee")
    require(t1["version"] == 3, "permanent failure must increment version exactly once")
    require(t1["dispatch_count"] == 1, "permanent failure must not reassign/increment dispatch_count")
    require(agent_map(snap)["a1"]["active_count"] == 0, "permanent failure must release a1")
    require(agent_map(snap)["a2"]["active_count"] == 0, "permanent failure must not assign a2")
    require(canonical_json(snap["reassignments"]) == before_reassignments,
            "permanent failure must not trigger reassignment")
    require(has_event(snap["escalations"]), "permanent escalation must be recorded")

    blocked = router.claim("t1", "a2", 3)
    assert_response_not_success(blocked, "claim after permanent escalation")
    require(get_ticket(router, "t1")["assignee"] is None,
            "escalated permanent-failure ticket must not be reassigned")


def check_agent_offline_sorted_reassignment_and_waiting():
    router = make_router(
        max_attempts=4,
        agents=[
            agent_spec("a1", capacity=2),
            agent_spec("a2", capacity=1),
        ],
        tickets=[ticket_spec("t2"), ticket_spec("t1")],
    )
    assert_response_success_like(router.claim("t1", "a1", 1), "offline setup claim t1")
    assert_response_success_like(router.claim("t2", "a1", 1), "offline setup claim t2")
    require(get_agent(router, "a1")["active_count"] == 2, "offline setup active_count mismatch")

    result = router.agent_offline("a1")
    require(isinstance(result, list), "agent_offline() must return a list")

    snap = get_snapshot(router)
    agents = agent_map(snap)
    tickets = ticket_map(snap)
    require(agents["a1"]["online"] is False, "agent_offline must mark agent offline")
    require(agents["a1"]["active_count"] == 0, "offline agent active_count must be zero")
    require(agents["a2"]["active_count"] == 1, "a2 must receive exactly one ticket due to capacity=1")

    require(tickets["t1"]["assignee"] == "a2",
            "ticket ids must be processed ascending so t1 receives scarce capacity first")
    require(tickets["t2"]["assignee"] is None,
            "t2 must wait unassigned after a2 reaches capacity")
    require(tickets["t2"]["status"] == "open", "waiting ticket must return to open status")
    require(tickets["t1"]["version"] == 3, "reassigned offline ticket version must increment once")
    require(tickets["t1"]["dispatch_count"] == 2,
            "reassigned offline ticket dispatch_count must increment once")
    require(tickets["t2"]["version"] == 3, "waiting offline ticket version must increment once")
    require(tickets["t2"]["dispatch_count"] == 1,
            "waiting offline ticket dispatch_count must not increment")
    require(all(t["assignee"] != "a1" for t in tickets.values()),
            "no ticket may still point to offline agent a1")


def check_agent_offline_escalates_at_dispatch_limit():
    router = make_router(
        max_attempts=1,
        agents=[agent_spec("a1", capacity=1), agent_spec("a2", capacity=2)],
        tickets=[ticket_spec("t1")],
    )
    assert_response_success_like(router.claim("t1", "a1", 1), "offline-limit setup claim")
    result = router.agent_offline("a1")
    require(isinstance(result, list), "agent_offline() must return a list")

    snap = get_snapshot(router)
    t1 = ticket_map(snap)["t1"]
    agents = agent_map(snap)
    require(t1["status"] == "escalated", "offline ticket at dispatch limit must escalate")
    require(t1["assignee"] is None, "escalated offline ticket must not be reassigned")
    require(t1["version"] == 3, "offline escalation must increment version exactly once")
    require(t1["dispatch_count"] == 1, "offline escalation must not increment dispatch_count")
    require(agents["a1"]["online"] is False, "offline agent must be marked offline")
    require(agents["a1"]["active_count"] == 0, "offline agent must have zero active tickets")
    require(agents["a2"]["active_count"] == 0, "a2 must not receive ticket over dispatch limit")
    require(has_event(snap["escalations"]), "offline escalation must be recorded")


def check_merge_duplicates_different_assignees_and_idempotency():
    canonical_messages = [
        {"seq": 2, "text": "z"},
        {"seq": 1, "text": "b"},
    ]
    duplicate_messages = [
        {"seq": 1, "text": "a"},
        {"seq": 2, "text": "z"},
        {"seq": 1, "text": "b"},
    ]
    router = make_router(
        max_attempts=4,
        agents=[agent_spec("a1", capacity=3), agent_spec("a2", capacity=3)],
        tickets=[
            ticket_spec(
                "t-z",
                created_at="2024-01-01T00:00:00Z",
                messages=canonical_messages,
            ),
            ticket_spec(
                "t-a",
                created_at="2024-01-02T00:00:00Z",
                messages=duplicate_messages,
            ),
        ],
    )
    assert_response_success_like(router.claim("t-z", "a1", 1), "merge setup claim canonical")
    assert_response_success_like(router.claim("t-a", "a2", 1), "merge setup claim duplicate")
    require(get_agent(router, "a1")["active_count"] == 1, "a1 setup active_count mismatch")
    require(get_agent(router, "a2")["active_count"] == 1, "a2 setup active_count mismatch")

    # Reverse argument order: canonical is still chosen by (created_at, id).
    merged = router.merge_duplicates("t-a", "t-z")
    assert_result_dict(merged, "merge_duplicates")
    assert_response_success_like(merged, "merge_duplicates")

    snap = get_snapshot(router)
    tickets = ticket_map(snap)
    agents = agent_map(snap)
    canonical = tickets["t-z"]
    duplicate = tickets["t-a"]

    require(canonical["assignee"] == "a1", "canonical must retain its own assignee")
    require(canonical["version"] == 3, "merge must increment canonical version exactly once")
    require(canonical["status"] != "merged", "canonical must not become merged")
    require(duplicate["status"] == "merged", "duplicate status must be merged")
    require(duplicate["merged_into"] == "t-z", "duplicate merged_into must point to canonical")
    require(duplicate["assignee"] is None, "duplicate's former assignee must be released")
    require(agents["a1"]["active_count"] == 1, "canonical assignee active_count must stay 1")
    require(agents["a2"]["active_count"] == 0, "duplicate assignee active_count must decrease to 0")

    expected_pairs = [(1, "a"), (1, "b"), (2, "z")]
    require(message_pairs(canonical["messages"]) == expected_pairs,
            "merged messages must be deduplicated and sorted by (seq, text)")
    require(contains_text(snap["conflicts"], "assignment") or
            contains_text(snap["conflicts"], "assignee"),
            "different assignees must record an assignment conflict")
    require(has_event(snap["merges"]), "merge must be recorded")

    after_first = canonical_json(router.snapshot())
    repeated = router.merge_duplicates("t-z", "t-a")
    assert_result_dict(repeated, "repeated merge_duplicates")
    require(has_string_token(repeated, "already_merged"),
            "repeated merge must return already_merged")
    after_second = canonical_json(router.snapshot())
    require(after_first == after_second,
            "repeated merge must be idempotent and must not duplicate/change state")


def check_merge_transfers_duplicate_assignee_to_unassigned_canonical():
    router = make_router(
        max_attempts=4,
        agents=[agent_spec("a1", skills=["billing"], capacity=2)],
        tickets=[
            ticket_spec(
                "m-a",
                group="billing",
                created_at="2024-05-01T00:00:00Z",
                messages=[{"seq": 1, "text": "canonical"}],
            ),
            ticket_spec(
                "m-b",
                group="billing",
                created_at="2024-05-01T00:00:00Z",
                messages=[{"seq": 2, "text": "duplicate"}],
            ),
        ],
    )
    assert_response_success_like(router.claim("m-b", "a1", 1), "merge transfer setup claim")

    merged = router.merge_duplicates("m-b", "m-a")
    assert_result_dict(merged, "merge transfer")
    assert_response_success_like(merged, "merge transfer")

    snap = get_snapshot(router)
    tickets = ticket_map(snap)
    agents = agent_map(snap)
    canonical = tickets["m-a"]
    duplicate = tickets["m-b"]

    require(canonical["assignee"] == "a1",
            "qualified duplicate assignee should transfer to unassigned canonical")
    require(canonical["version"] == 2,
            "unassigned canonical version must increment once during merge/transfer")
    require(canonical["status"] != "merged", "tie-break canonical m-a must remain non-merged")
    require(duplicate["status"] == "merged", "tie-break duplicate m-b must be merged")
    require(duplicate["merged_into"] == "m-a",
            "same-created_at tie must choose lexicographically smaller id m-a as canonical")
    require(agents["a1"]["active_count"] == 1,
            "transferred assignee active_count must remain exactly 1")
    require(message_pairs(canonical["messages"]) == [(1, "canonical"), (2, "duplicate")],
            "transfer merge lost or misordered messages")


def check_merge_does_not_transfer_to_unqualified_assignee():
    router = make_router(
        max_attempts=4,
        agents=[agent_spec("a1", skills=["other"], capacity=2)],
        tickets=[
            ticket_spec("c", group="billing", created_at="2024-01-01T00:00:00Z"),
            ticket_spec("d", group="other", created_at="2024-01-02T00:00:00Z"),
        ],
    )
    assert_response_success_like(router.claim("d", "a1", 1), "ineligible transfer setup claim")

    merged = router.merge_duplicates("c", "d")
    assert_result_dict(merged, "ineligible merge transfer")
    assert_response_success_like(merged, "ineligible merge transfer")

    snap = get_snapshot(router)
    canonical = ticket_map(snap)["c"]
    duplicate = ticket_map(snap)["d"]
    agents = agent_map(snap)
    require(canonical["assignee"] is None,
            "unqualified duplicate assignee must not transfer to canonical")
    require(canonical["version"] == 2, "merge into unassigned canonical must increment version once")
    require(duplicate["status"] == "merged", "duplicate must be merged")
    require(duplicate["merged_into"] == "c", "duplicate merged_into mismatch")
    require(agents["a1"]["active_count"] == 0,
            "ineligible duplicate assignee must be released")


def check_unittest_suite():
    require(WORKSPACE is not None, "workspace directory unavailable")
    tests_dir = pathlib.Path(WORKSPACE) / "tests"
    require(tests_dir.is_dir(), "workspace/tests directory is missing")
    test_files = list(tests_dir.rglob("test*.py"))
    require(len(test_files) > 0, "no unittest test*.py files found under tests/")

    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(WORKSPACE) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    if TEMP_ROOT is not None:
        env["TMPDIR"] = str(TEMP_ROOT)

    completed = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=str(WORKSPACE),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=90,
        check=False,
    )

    if TEMP_ROOT is not None:
        out_path = pathlib.Path(TEMP_ROOT) / "unittest_stdout.txt"
        err_path = pathlib.Path(TEMP_ROOT) / "unittest_stderr.txt"
        out_path.write_text(completed.stdout, encoding="utf-8")
        err_path.write_text(completed.stderr, encoding="utf-8")

    combined = (completed.stdout or "") + "\n" + (completed.stderr or "")
    require(completed.returncode == 0,
            f"unittest discover failed with exit code {completed.returncode}: {combined[-1500:]}")
    match = re.search(r"Ran\s+(\d+)\s+tests?", combined)
    require(match is not None, "unittest output did not report a test count")
    test_count = int(match.group(1))
    require(test_count > 0, "unittest discovered/runs zero tests")


def import_ticket_router(workspace):
    global TicketRouter
    workspace = pathlib.Path(workspace).resolve()
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(workspace))

    module = importlib.import_module("ticket_router")

    module_locations = []
    module_file = getattr(module, "__file__", None)
    if module_file:
        module_locations.append(pathlib.Path(module_file).resolve())
    for package_dir in getattr(module, "__path__", []) or []:
        module_locations.append(pathlib.Path(package_dir).resolve())

    require(module_locations, "ticket_router has no filesystem location")
    workspace_text = str(workspace) + os.sep
    require(
        any(str(loc) == str(workspace) or str(loc).startswith(workspace_text)
            for loc in module_locations),
        "ticket_router was not imported from workspace_dir",
    )

    require(hasattr(module, "TicketRouter"), "ticket_router does not expose TicketRouter")
    TicketRouter = getattr(module, "TicketRouter")


def main():
    global WORKSPACE, TEMP_ROOT, TicketRouter

    if len(sys.argv) != 2:
        failure = "usage: python3 check.py <workspace_dir>"
        record_check("command_line_arguments", False, failure)
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES},
                         ensure_ascii=False, separators=(",", ":")))
        return 1

    WORKSPACE = pathlib.Path(sys.argv[1]).resolve()
    if not WORKSPACE.is_dir():
        record_check("workspace_directory", False, f"workspace directory not found: {WORKSPACE}")
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES},
                         ensure_ascii=False, separators=(",", ":")))
        return 1

    try:
        with tempfile.TemporaryDirectory(prefix="ticket_router_check_") as temp_dir:
            TEMP_ROOT = temp_dir

            try:
                import_ticket_router(WORKSPACE)
                record_check("import_ticket_router", True)
            except Exception as exc:
                TicketRouter = None
                record_check("import_ticket_router", False, f"{type(exc).__name__}: {exc}")

            checks_to_run = [
                ("construct_and_snapshot_api", check_import_and_constructor),
                ("snapshot_contract_and_sorting", check_snapshot_contract_and_sorting),
                ("claim_conflict_winner_and_idempotency",
                 check_claim_conflict_winner_and_idempotency),
                ("claim_version_conflict_retries_latest",
                 check_claim_retries_latest_on_open_unassigned_version_mismatch),
                ("claim_eligibility_rejections", check_claim_eligibility_rejections),
                ("transient_reassign_selection_rules",
                 check_transient_reassign_selection_rules),
                ("transient_reassign_original_fallback",
                 check_transient_reassign_falls_back_to_original_agent),
                ("transient_attempt_limit_escalation",
                 check_transient_reaches_attempt_limit_and_escalates),
                ("failure_authorization_and_version_conflicts",
                 check_failure_authorization_and_version_conflicts),
                ("permanent_failure_no_reassignment",
                 check_permanent_failure_escalates_without_reassignment),
                ("agent_offline_sorted_capacity_handling",
                 check_agent_offline_sorted_reassignment_and_waiting),
                ("agent_offline_attempt_limit_escalation",
                 check_agent_offline_escalates_at_dispatch_limit),
                ("merge_duplicates_different_assignees_idempotency",
                 check_merge_duplicates_different_assignees_and_idempotency),
                ("merge_transfers_qualified_assignee",
                 check_merge_transfers_duplicate_assignee_to_unassigned_canonical),
                ("merge_rejects_unqualified_transfer",
                 check_merge_does_not_transfer_to_unqualified_assignee),
                ("unittest_suite", check_unittest_suite),
            ]

            for name, fn in checks_to_run:
                if TicketRouter is None:
                    record_check(name, False, "TicketRouter unavailable due to import failure")
                else:
                    run_check(name, fn)

    except Exception as exc:
        record_check("check_script_execution", False, f"{type(exc).__name__}: {exc}")

    passed = bool(CHECKS) and all(item["pass"] for item in CHECKS) and not FAILURES
    output = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
