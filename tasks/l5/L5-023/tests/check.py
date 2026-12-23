import sys, os, json, subprocess, tempfile, copy
from pathlib import Path
from collections import Counter

if len(sys.argv) != 2:
    out = {
        "pass": False,
        "checks": [],
        "failures": ["usage: python3 check.py <workspace_dir>"],
    }
    print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    sys.exit(1)

WORKSPACE = Path(sys.argv[1]).resolve()

if not WORKSPACE.is_dir():
    out = {
        "pass": False,
        "checks": [],
        "failures": [f"workspace_dir does not exist or is not a directory: {WORKSPACE}"],
    }
    print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    sys.exit(1)

ENV = os.environ.copy()
ENV["PYTHONPATH"] = str(WORKSPACE)
ENV["PYTHONDONTWRITEBYTECODE"] = "1"
ENV["PYTHONIOENCODING"] = "utf-8"
ENV["PYTHONUTF8"] = "1"

CHECKS = []
FAILURES = []


def record(name, fn):
    try:
        fn()
    except Exception as exc:
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {type(exc).__name__}: {exc}")
    else:
        CHECKS.append({"name": name, "pass": True})


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def brief(value, limit=1000):
    if isinstance(value, bytes):
        text = value.decode("utf-8", "replace")
    else:
        text = str(value)
    text = text.replace("\r", "\\r").replace("\n", "\\n")
    if len(text) > limit:
        text = text[:limit] + "...[truncated]"
    return text


def run_cmd(cmd, cwd=None, timeout=90):
    return subprocess.run(
        cmd,
        cwd=str(cwd or WORKSPACE),
        env=ENV,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def run_cli(args, timeout=90):
    return run_cmd([sys.executable, "-m", "incident_router.cli"] + list(args), timeout=timeout)


def make_service(name, team="team", allowed_tools=None, escalation=None, tier=1):
    if allowed_tools is None:
        allowed_tools = ["bash"]
    if escalation is None:
        escalation = []
    return {
        "service": name,
        "team": team,
        "tier": tier,
        "allowed_tools": list(allowed_tools),
        "runbook_url": f"https://runbooks.example/{name}",
        "escalation": list(escalation),
    }


def make_engineer(
    eid,
    teams=None,
    skills=None,
    tools=None,
    timezone="+00:00",
    shift_start="00:00",
    shift_end="23:59",
    max_concurrent=5,
    open_incidents=0,
    hourly_cost_cents=100,
    oncall=True,
):
    if teams is None:
        teams = ["team"]
    if skills is None:
        skills = []
    if tools is None:
        tools = ["bash"]
    return {
        "id": eid,
        "teams": list(teams),
        "skills": list(skills),
        "tools": list(tools),
        "timezone": timezone,
        "shift_local": {"start": shift_start, "end": shift_end},
        "max_concurrent": max_concurrent,
        "open_incidents": open_incidents,
        "hourly_cost_cents": hourly_cost_cents,
        "oncall": oncall,
    }


def make_incident(
    iid,
    service,
    severity="P1",
    timestamp="2025-01-01T12:00:00Z",
    required_skills=None,
    required_tools=None,
):
    if required_skills is None:
        required_skills = []
    if required_tools is None:
        required_tools = ["bash"]
    return {
        "id": iid,
        "service": service,
        "severity": severity,
        "timestamp": timestamp,
        "required_skills": list(required_skills),
        "required_tools": list(required_tools),
    }


API_RUNNER = r'''
import sys, json, copy

out_path = sys.argv[1]
sp, ep, ip = sys.argv[2:5]

def emit(obj):
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)

try:
    import incident_router
    fn = getattr(incident_router, "assign_incidents")
except BaseException as exc:
    emit({
        "ok": False,
        "phase": "import",
        "type": type(exc).__name__,
        "is_value_error": isinstance(exc, ValueError),
        "msg": str(exc),
    })
    sys.exit(0)

try:
    with open(sp, encoding="utf-8") as f:
        services = json.load(f)
    with open(ep, encoding="utf-8") as f:
        engineers = json.load(f)
    with open(ip, encoding="utf-8") as f:
        incidents = json.load(f)
except BaseException as exc:
    emit({
        "ok": False,
        "phase": "read_fixture",
        "type": type(exc).__name__,
        "is_value_error": isinstance(exc, ValueError),
        "msg": str(exc),
    })
    sys.exit(0)

services_orig = copy.deepcopy(services)
engineers_orig = copy.deepcopy(engineers)
incidents_orig = copy.deepcopy(incidents)

try:
    result = fn(services, engineers, incidents)
except BaseException as exc:
    emit({
        "ok": False,
        "phase": "call",
        "type": type(exc).__name__,
        "is_value_error": isinstance(exc, ValueError),
        "msg": str(exc),
    })
    sys.exit(0)

unchanged = (
    services == services_orig
    and engineers == engineers_orig
    and incidents == incidents_orig
)

try:
    json.dumps(result, ensure_ascii=False)
except BaseException as exc:
    emit({
        "ok": False,
        "phase": "result_json",
        "type": type(exc).__name__,
        "is_value_error": isinstance(exc, ValueError),
        "msg": str(exc),
        "unchanged": unchanged,
    })
    sys.exit(0)

emit({
    "ok": True,
    "result": result,
    "unchanged": unchanged,
})
'''


def write_fixture(tmp_root, tag, services, engineers, incidents):
    d = Path(tmp_root) / tag
    d.mkdir(parents=True, exist_ok=True)
    sp = d / "services.json"
    ep = d / "engineers.json"
    ip = d / "incidents.json"
    sp.write_text(json.dumps(services, ensure_ascii=False), encoding="utf-8")
    ep.write_text(json.dumps(engineers, ensure_ascii=False), encoding="utf-8")
    ip.write_text(json.dumps(incidents, ensure_ascii=False), encoding="utf-8")
    return sp, ep, ip


def call_api(tmp_root, tag, services, engineers, incidents):
    sp, ep, ip = write_fixture(tmp_root, tag, services, engineers, incidents)
    out_path = Path(tmp_root) / tag / "api_result.json"
    proc = run_cmd(
        [sys.executable, "-c", API_RUNNER, str(out_path), str(sp), str(ep), str(ip)],
        cwd=WORKSPACE,
        timeout=90,
    )
    if proc.returncode != 0 or not out_path.exists():
        raise RuntimeError(
            "assign_incidents runner failed: "
            f"rc={proc.returncode}, stderr={brief(proc.stderr)}"
        )
    return json.loads(out_path.read_text(encoding="utf-8"))


def require_api_ok(response):
    if not response.get("ok"):
        raise AssertionError(
            "assign_incidents raised/failed: "
            f"phase={response.get('phase')}, type={response.get('type')}, "
            f"msg={response.get('msg')}"
        )
    result = response.get("result")
    require(isinstance(result, dict), "assign_incidents result is not a dict")
    require(isinstance(result.get("assignments"), list), "result.assignments is not a list")
    require(isinstance(result.get("unassigned"), list), "result.unassigned is not a list")
    return result


def dedup_preserve(items):
    seen = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def assignment_by_id(result, incident_id):
    found = [
        a for a in result.get("assignments", [])
        if isinstance(a, dict) and a.get("incident_id") == incident_id
    ]
    require(len(found) == 1, f"expected one assignment for {incident_id}, got {len(found)}")
    return found[0]


def unassigned_by_id(result, incident_id):
    found = [
        u for u in result.get("unassigned", [])
        if isinstance(u, dict) and u.get("incident_id") == incident_id
    ]
    require(len(found) == 1, f"expected one unassigned entry for {incident_id}, got {len(found)}")
    return found[0]


def check_deliverables():
    required_files = [
        "incident_router/__init__.py",
        "incident_router/cli.py",
        "tests/test_router.py",
        "README.md",
    ]
    for rel in required_files:
        p = WORKSPACE / rel
        require(p.is_file(), f"missing deliverable: {rel}")
    require((WORKSPACE / "README.md").stat().st_size > 0, "README.md is empty")


def check_api_export(tmp_root):
    services = [make_service("svc", team="team")]
    engineers = [make_engineer("e1", teams=["team"], tools=["bash"])]
    incidents = [make_incident("i1", "svc", "P1", "2025-01-01T10:00:00Z",
                               required_tools=["bash"])]
    response = call_api(tmp_root, "api_export", services, engineers, incidents)
    result = require_api_ok(response)
    require(response.get("unchanged") is True, "assign_incidents mutated its inputs")
    require(len(result["assignments"]) == 1, "expected one assignment")
    require(result["assignments"][0].get("incident_id") == "i1", "wrong incident assignment")


def check_base_cli():
    r = run_cli([
        "plan",
        "--services", "data/services.json",
        "--engineers", "data/engineers.json",
        "--incidents", "data/incidents.json",
    ])
    require(r.returncode == 0, f"base CLI exited {r.returncode}: {brief(r.stderr)}")
    require(r.stdout.strip() != b"", "base CLI produced empty stdout")
    try:
        plan = json.loads(r.stdout.decode("utf-8"))
    except Exception as exc:
        raise AssertionError(f"base CLI output is not valid JSON: {exc}") from exc
    require(isinstance(plan, dict), "base CLI JSON root is not an object")
    require(isinstance(plan.get("assignments"), list), "assignments missing or not a list")
    require(isinstance(plan.get("unassigned"), list), "unassigned missing or not a list")

    services_data = json.loads((WORKSPACE / "data/services.json").read_text(encoding="utf-8"))
    engineers_data = json.loads((WORKSPACE / "data/engineers.json").read_text(encoding="utf-8"))
    incidents_data = json.loads((WORKSPACE / "data/incidents.json").read_text(encoding="utf-8"))

    services_by_name = {s["service"]: s for s in services_data}
    engineers_by_id = {e["id"]: e for e in engineers_data}
    incidents_by_id = {i["id"]: i for i in incidents_data}

    seen_ids = []

    for a in plan["assignments"]:
        require(isinstance(a, dict), "assignment entry is not an object")
        for key in ("incident_id", "severity", "stage", "primary", "secondary", "runbook_url"):
            require(key in a, f"assignment missing field {key}")
        iid = a["incident_id"]
        require(iid in incidents_by_id, f"unknown incident in assignment: {iid}")
        ev = incidents_by_id[iid]
        require(a["severity"] == ev["severity"], f"severity mismatch for {iid}")

        primary = a["primary"]
        require(isinstance(primary, dict), f"primary is not an object for {iid}")
        require("engineer_id" in primary and "tools" in primary, f"primary missing fields for {iid}")
        require(primary["engineer_id"] in engineers_by_id,
                f"unknown primary engineer {primary['engineer_id']} for {iid}")
        require(isinstance(primary["tools"], list), f"primary.tools not a list for {iid}")

        expected_tools = dedup_preserve(ev.get("required_tools", []))
        require(primary["tools"] == expected_tools,
                f"primary tools mismatch for {iid}: {primary['tools']} != {expected_tools}")

        secondary = a["secondary"]
        if ev["severity"] == "P0":
            require(isinstance(secondary, dict), f"P0 assignment lacks secondary for {iid}")
            require("engineer_id" in secondary and "tools" in secondary,
                    f"secondary missing fields for {iid}")
            require(secondary["engineer_id"] in engineers_by_id,
                    f"unknown secondary engineer {secondary['engineer_id']} for {iid}")
            require(secondary["engineer_id"] != primary["engineer_id"],
                    f"P0 primary and secondary must differ for {iid}")
            require(secondary["tools"] == expected_tools,
                    f"secondary tools mismatch for {iid}")
        else:
            require(secondary is None, f"non-P0 assignment must have secondary null for {iid}")

        svc = services_by_name.get(ev["service"])
        require(svc is not None, f"assigned incident references unknown service: {iid}")
        require(a["runbook_url"] == svc["runbook_url"], f"runbook_url mismatch for {iid}")
        require(
            a["stage"] == "owner_team" or a["stage"] in svc.get("escalation", []),
            f"invalid stage {a['stage']} for {iid}",
        )
        seen_ids.append(iid)

    allowed_reasons = {"tool_not_allowed", "insufficient_responders", "unknown_service"}
    for u in plan["unassigned"]:
        require(isinstance(u, dict), "unassigned entry is not an object")
        require("incident_id" in u and "reason" in u, "unassigned entry missing fields")
        require(u["incident_id"] in incidents_by_id,
                f"unknown incident in unassigned: {u['incident_id']}")
        require(u["reason"] in allowed_reasons, f"invalid unassigned reason: {u['reason']}")
        seen_ids.append(u["incident_id"])

    expected_ids = [i["id"] for i in incidents_data]
    require(Counter(seen_ids) == Counter(expected_ids),
            "assignments and unassigned do not cover every incident exactly once")


def check_repeat_byte_identical():
    args = [
        "plan",
        "--services", "data/services.json",
        "--engineers", "data/engineers.json",
        "--incidents", "data/incidents.json",
    ]
    r1 = run_cli(args)
    r2 = run_cli(args)
    require(r1.returncode == 0, f"first run exited {r1.returncode}")
    require(r2.returncode == 0, f"second run exited {r2.returncode}")
    require(r1.stdout == r2.stdout, "repeated CLI runs produced different stdout bytes")


def check_cli_out_option(tmp_root):
    out_path = Path(tmp_root) / "plan_out.json"
    if out_path.exists():
        out_path.unlink()

    r_out = run_cli([
        "plan",
        "--services", "data/services.json",
        "--engineers", "data/engineers.json",
        "--incidents", "data/incidents.json",
        "--out", str(out_path),
    ])
    require(r_out.returncode == 0, f"--out run exited {r_out.returncode}: {brief(r_out.stderr)}")
    require(out_path.is_file(), "--out did not create output file")
    try:
        file_plan = json.loads(out_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise AssertionError(f"--out file is not valid JSON: {exc}") from exc

    r_stdout = run_cli([
        "plan",
        "--services", "data/services.json",
        "--engineers", "data/engineers.json",
        "--incidents", "data/incidents.json",
    ])
    require(r_stdout.returncode == 0, f"stdout comparison run exited {r_stdout.returncode}")
    stdout_plan = json.loads(r_stdout.stdout.decode("utf-8"))
    require(file_plan == stdout_plan, "--out file content differs from stdout plan")


def check_base_inputs_unchanged(tmp_root):
    paths = [
        WORKSPACE / "data/services.json",
        WORKSPACE / "data/engineers.json",
        WORKSPACE / "data/incidents.json",
    ]
    before = [p.read_bytes() for p in paths]
    r = run_cli([
        "plan",
        "--services", "data/services.json",
        "--engineers", "data/engineers.json",
        "--incidents", "data/incidents.json",
    ])
    require(r.returncode == 0, f"CLI failed while checking input immutability: {brief(r.stderr)}")
    after = [p.read_bytes() for p in paths]
    require(before == after, "CLI modified input data files")


def check_timezone_hidden_a(tmp_root):
    services = [make_service("svc-a", team="apps")]
    engineers = [
        make_engineer("east", teams=["apps"], skills=["net"], tools=["bash"],
                      timezone="+08:00", shift_start="09:00", shift_end="18:00",
                      hourly_cost_cents=500),
        make_engineer("west", teams=["apps"], skills=["net"], tools=["bash"],
                      timezone="-05:00", shift_start="09:00", shift_end="18:00",
                      hourly_cost_cents=1),
    ]
    incidents = [
        make_incident("tz-a", "svc-a", "P1", "2025-06-15T02:30:00Z",
                      required_skills=["net"], required_tools=["bash"]),
    ]
    response = call_api(tmp_root, "timezone_a", services, engineers, incidents)
    result = require_api_ok(response)
    require(len(result["assignments"]) == 1, "hidden A should produce one assignment")
    require(len(result["unassigned"]) == 0, "hidden A should have no unassigned entries")
    a = result["assignments"][0]
    require(a["incident_id"] == "tz-a", "wrong incident in hidden A")
    require(a["stage"] == "owner_team", f"hidden A stage wrong: {a.get('stage')}")
    require(a["primary"]["engineer_id"] == "east",
            f"hidden A selected {a['primary']['engineer_id']} instead of east")
    require(a["secondary"] is None, "hidden A secondary must be null")


def check_timestamp_offset_normalization(tmp_root):
    services = [make_service("svc-off", team="off")]
    engineers = [
        make_engineer("utc_eng", teams=["off"], tools=["bash"],
                      timezone="+00:00", shift_start="10:00", shift_end="11:00"),
    ]
    incidents = [
        make_incident("off_pos", "svc-off", "P1", "2025-01-15T12:30:00+02:00",
                      required_tools=["bash"]),
        make_incident("off_neg", "svc-off", "P1", "2025-01-15T05:45:00-05:00",
                      required_tools=["bash"]),
    ]
    response = call_api(tmp_root, "offset_time", services, engineers, incidents)
    result = require_api_ok(response)
    ids = {a["incident_id"] for a in result["assignments"]}
    require(ids == {"off_pos", "off_neg"},
            f"offset timestamp normalization failed, assigned={ids}")
    require(len(result["unassigned"]) == 0, "offset timestamp events unexpectedly unassigned")


def check_cross_midnight_shift(tmp_root):
    services = [make_service("svc-night", team="night")]
    engineers = [
        make_engineer("night_eng", teams=["night"], tools=["bash"],
                      timezone="+00:00", shift_start="22:00", shift_end="06:00",
                      max_concurrent=10),
    ]
    incidents = [
        make_incident("night_late", "svc-night", "P1", "2025-01-15T23:30:00Z",
                      required_tools=["bash"]),
        make_incident("night_early", "svc-night", "P1", "2025-01-16T05:30:00Z",
                      required_tools=["bash"]),
        make_incident("night_out", "svc-night", "P1", "2025-01-16T12:00:00Z",
                      required_tools=["bash"]),
    ]
    response = call_api(tmp_root, "cross_midnight", services, engineers, incidents)
    result = require_api_ok(response)
    assigned_ids = [a["incident_id"] for a in result["assignments"]]
    require(assigned_ids == ["night_late", "night_early"],
            f"cross-midnight assignments wrong: {assigned_ids}")
    require(len(result["unassigned"]) == 1, "cross-midnight should leave one unassigned")
    u = result["unassigned"][0]
    require(u["incident_id"] == "night_out" and u["reason"] == "insufficient_responders",
            f"cross-midnight outside-shift reason wrong: {u}")


def check_p0_escalation_two_candidates(tmp_root):
    services = [
        make_service("svc-p0", team="app", escalation=["team:sre"]),
    ]
    engineers = [
        make_engineer("owner1", teams=["app"], skills=["x"], tools=["bash"],
                      hourly_cost_cents=10),
        make_engineer("sre1", teams=["sre"], skills=["x"], tools=["bash"],
                      hourly_cost_cents=20),
        make_engineer("sre2", teams=["sre"], skills=["x"], tools=["bash"],
                      hourly_cost_cents=30),
    ]
    incidents = [
        make_incident("p0-a", "svc-p0", "P0", "2025-01-01T12:00:00Z",
                      required_skills=["x"], required_tools=["bash"]),
    ]
    response = call_api(tmp_root, "p0_escalation", services, engineers, incidents)
    result = require_api_ok(response)
    require(len(result["assignments"]) == 1, "P0 escalation should assign")
    require(len(result["unassigned"]) == 0, "P0 escalation should not be unassigned")
    a = result["assignments"][0]
    require(a["stage"] == "team:sre", f"P0 stage should be team:sre, got {a['stage']}")
    require(a["primary"]["engineer_id"] == "sre1",
            f"P0 primary sort wrong: {a['primary']['engineer_id']}")
    require(a["secondary"] is not None, "P0 secondary is null")
    require(a["secondary"]["engineer_id"] == "sre2",
            f"P0 secondary sort wrong: {a['secondary']['engineer_id']}")
    require(a["primary"]["engineer_id"] != a["secondary"]["engineer_id"],
            "P0 engineers must be distinct")


def check_p0_all_stages_insufficient(tmp_root):
    services = [
        make_service("svc-p0b", team="app", escalation=["team:sre", "manager:m1"]),
    ]
    engineers = [
        make_engineer("owner1", teams=["app"], skills=["x"], tools=["bash"]),
        make_engineer("sre1", teams=["sre"], skills=["x"], tools=["bash"]),
        make_engineer("m1", teams=["other"], skills=[], tools=["bash"]),
    ]
    incidents = [
        make_incident("p0-b", "svc-p0b", "P0", "2025-01-01T12:00:00Z",
                      required_skills=["x"], required_tools=["bash"]),
    ]
    response = call_api(tmp_root, "p0_insufficient", services, engineers, incidents)
    result = require_api_ok(response)
    require(len(result["assignments"]) == 0, "insufficient P0 must not be assigned")
    require(len(result["unassigned"]) == 1, "insufficient P0 must appear in unassigned")
    u = result["unassigned"][0]
    require(u["incident_id"] == "p0-b" and u["reason"] == "insufficient_responders",
            f"wrong P0 unassigned result: {u}")


def check_tool_whitelist_and_dedup(tmp_root):
    services = [
        make_service("svc-ok", team="app", allowed_tools=["b", "a"]),
        make_service("svc-bad", team="app", allowed_tools=["b"]),
    ]
    engineers = [
        make_engineer("eng", teams=["app"], tools=["a", "b"]),
    ]
    incidents = [
        make_incident("bad-tool", "svc-bad", "P1", "2025-01-01T01:00:00Z",
                      required_tools=["b", "x"]),
        make_incident("dedup", "svc-ok", "P1", "2025-01-01T02:00:00Z",
                      required_tools=["b", "a", "b"]),
    ]
    response = call_api(tmp_root, "tool_dedup", services, engineers, incidents)
    result = require_api_ok(response)

    u = unassigned_by_id(result, "bad-tool")
    require(u["reason"] == "tool_not_allowed",
            f"bad tool incident reason wrong: {u['reason']}")

    a = assignment_by_id(result, "dedup")
    require(a["primary"]["tools"] == ["b", "a"],
            f"required_tools dedup/input order wrong: {a['primary']['tools']}")


def check_capacity_escalation(tmp_root):
    services = [
        make_service("svc-cap", team="app", escalation=["team:sre"]),
    ]
    engineers = [
        make_engineer("app1", teams=["app"], skills=["x"], tools=["bash"],
                      max_concurrent=1, open_incidents=0),
        make_engineer("sre1", teams=["sre"], skills=["x"], tools=["bash"],
                      max_concurrent=1, open_incidents=0),
    ]
    incidents = [
        make_incident("cap1", "svc-cap", "P1", "2025-01-01T01:00:00Z",
                      required_skills=["x"], required_tools=["bash"]),
        make_incident("cap2", "svc-cap", "P1", "2025-01-01T02:00:00Z",
                      required_skills=["x"], required_tools=["bash"]),
        make_incident("cap3", "svc-cap", "P1", "2025-01-01T03:00:00Z",
                      required_skills=["x"], required_tools=["bash"]),
    ]
    response = call_api(tmp_root, "capacity", services, engineers, incidents)
    result = require_api_ok(response)
    require(len(result["assignments"]) == 2, "capacity fixture should assign two events")
    require(len(result["unassigned"]) == 1, "capacity fixture should leave one unassigned")

    require(result["assignments"][0]["incident_id"] == "cap1",
            "capacity assignment order wrong for cap1")
    require(result["assignments"][0]["stage"] == "owner_team",
            "cap1 should use owner_team")
    require(result["assignments"][0]["primary"]["engineer_id"] == "app1",
            "cap1 should use app1")

    require(result["assignments"][1]["incident_id"] == "cap2",
            "capacity assignment order wrong for cap2")
    require(result["assignments"][1]["stage"] == "team:sre",
            f"cap2 should escalate to team:sre, got {result['assignments'][1]['stage']}")
    require(result["assignments"][1]["primary"]["engineer_id"] == "sre1",
            "cap2 should use sre1")

    u = result["unassigned"][0]
    require(u["incident_id"] == "cap3" and u["reason"] == "insufficient_responders",
            f"cap3 should be insufficient_responders, got {u}")


def check_selection_sort_key(tmp_root):
    services = [make_service("svc-sort", team="app")]
    engineers = [
        make_engineer("m", teams=["app"], hourly_cost_cents=10, open_incidents=0),
        make_engineer("z", teams=["app"], hourly_cost_cents=10, open_incidents=0),
        make_engineer("a", teams=["app"], hourly_cost_cents=20, open_incidents=0),
        make_engineer("d", teams=["app"], hourly_cost_cents=0, open_incidents=1),
    ]
    incidents = [
        make_incident("s1", "svc-sort", "P1", "2025-01-01T10:00:00Z"),
        make_incident("s2", "svc-sort", "P1", "2025-01-01T11:00:00Z"),
        make_incident("s3", "svc-sort", "P1", "2025-01-01T12:00:00Z"),
        make_incident("s4", "svc-sort", "P1", "2025-01-01T13:00:00Z"),
    ]
    response = call_api(tmp_root, "selection_sort", services, engineers, incidents)
    result = require_api_ok(response)
    selected = [a["primary"]["engineer_id"] for a in result["assignments"]]
    require(selected == ["m", "z", "a", "d"],
            f"selection sort order wrong: {selected}")


def check_processing_order_assignments(tmp_root):
    services = [make_service("svc-order", team="app")]
    engineers = [
        make_engineer("e1", teams=["app"], max_concurrent=20, hourly_cost_cents=100),
        make_engineer("e2", teams=["app"], max_concurrent=20, hourly_cost_cents=200),
    ]
    incidents = [
        make_incident("p2later", "svc-order", "P2", "2025-01-01T03:00:00Z"),
        make_incident("p1b", "svc-order", "P1", "2025-01-01T02:00:00Z"),
        make_incident("p1offset", "svc-order", "P1", "2025-01-01T03:00:00+02:00"),
        make_incident("p1a", "svc-order", "P1", "2025-01-01T02:00:00Z"),
        make_incident("p0", "svc-order", "P0", "2025-01-01T23:00:00Z"),
        make_incident("p3", "svc-order", "P3", "2025-01-01T00:30:00Z"),
    ]
    response = call_api(tmp_root, "order_assign", services, engineers, incidents)
    result = require_api_ok(response)
    order = [a["incident_id"] for a in result["assignments"]]
    expected = ["p0", "p1offset", "p1a", "p1b", "p2later", "p3"]
    require(order == expected, f"assignment processing order wrong: {order} != {expected}")
    require(len(result["unassigned"]) == 0, "order fixture should be fully assigned")


def check_processing_order_unassigned(tmp_root):
    services = [
        make_service("svc-none", team="app", allowed_tools=["bash"]),
        make_service("svc-tool", team="app", allowed_tools=["bash"]),
    ]
    engineers = []
    incidents = [
        make_incident("u_p2", "missing-service-2", "P2", "2025-01-01T03:00:00Z",
                      required_tools=["bash"]),
        make_incident("u_p1b", "svc-tool", "P1", "2025-01-01T02:00:00Z",
                      required_tools=["rm"]),
        make_incident("u_p1a", "svc-none", "P1", "2025-01-01T01:00:00Z",
                      required_tools=["bash"]),
        make_incident("u_p0", "missing-service-0", "P0", "2025-01-01T20:00:00Z",
                      required_tools=["bash"]),
    ]
    response = call_api(tmp_root, "order_unassigned", services, engineers, incidents)
    result = require_api_ok(response)
    require(len(result["assignments"]) == 0, "unassigned order fixture should have no assignments")
    order = [u["incident_id"] for u in result["unassigned"]]
    expected = ["u_p0", "u_p1a", "u_p1b", "u_p2"]
    require(order == expected, f"unassigned processing order wrong: {order} != {expected}")
    reasons = {u["incident_id"]: u["reason"] for u in result["unassigned"]}
    require(reasons["u_p0"] == "unknown_service", "P0 unknown service reason wrong")
    require(reasons["u_p1a"] == "insufficient_responders", "no-engineer reason wrong")
    require(reasons["u_p1b"] == "tool_not_allowed", "tool_not_allowed reason wrong")
    require(reasons["u_p2"] == "unknown_service", "unknown service reason wrong")


def check_manager_stage(tmp_root):
    services = [
        make_service("svc-m-ok", team="owner", escalation=["manager:m_ok"]),
        make_service("svc-m-tool", team="owner", escalation=["manager:m_tool"]),
        make_service("svc-m-off", team="owner", escalation=["manager:m_off"]),
        make_service("svc-m-shift", team="owner", escalation=["manager:m_shift"]),
        make_service("svc-m-cap", team="owner", escalation=["manager:m_cap"]),
    ]
    engineers = [
        make_engineer("m_ok", teams=["other"], skills=[], tools=["bash"]),
        make_engineer("m_tool", teams=["other"], skills=["special"], tools=[]),
        make_engineer("m_off", teams=["other"], skills=["special"], tools=["bash"],
                      oncall=False),
        make_engineer("m_shift", teams=["other"], skills=["special"], tools=["bash"],
                      shift_start="09:00", shift_end="18:00"),
        make_engineer("m_cap", teams=["other"], skills=["special"], tools=["bash"],
                      max_concurrent=1, open_incidents=1),
    ]
    incidents = [
        make_incident("ev-ok", "svc-m-ok", "P1", "2025-01-01T22:00:00Z",
                      required_skills=["special"], required_tools=["bash"]),
        make_incident("ev-tool", "svc-m-tool", "P1", "2025-01-01T22:00:00Z",
                      required_skills=["special"], required_tools=["bash"]),
        make_incident("ev-off", "svc-m-off", "P1", "2025-01-01T22:00:00Z",
                      required_skills=["special"], required_tools=["bash"]),
        make_incident("ev-shift", "svc-m-shift", "P1", "2025-01-01T22:00:00Z",
                      required_skills=["special"], required_tools=["bash"]),
        make_incident("ev-cap", "svc-m-cap", "P1", "2025-01-01T22:00:00Z",
                      required_skills=["special"], required_tools=["bash"]),
    ]
    response = call_api(tmp_root, "manager", services, engineers, incidents)
    result = require_api_ok(response)

    require(len(result["assignments"]) == 1,
            f"manager fixture should assign exactly one, got {len(result['assignments'])}")
    a = result["assignments"][0]
    require(a["incident_id"] == "ev-ok", "wrong incident assigned by manager stage")
    require(a["primary"]["engineer_id"] == "m_ok", "manager selected wrong engineer")
    require(a["stage"] == "manager:m_ok",
            f"manager stage string wrong: {a['stage']}")
    require(a["secondary"] is None, "P1 manager assignment secondary must be null")

    unassigned_map = {u["incident_id"]: u["reason"] for u in result["unassigned"]}
    expected_unassigned = {"ev-tool", "ev-off", "ev-shift", "ev-cap"}
    require(set(unassigned_map.keys()) == expected_unassigned,
            f"manager failed-incident set wrong: {set(unassigned_map.keys())}")
    for iid in expected_unassigned:
        require(unassigned_map[iid] == "insufficient_responders",
                f"manager failed incident {iid} reason wrong: {unassigned_map[iid]}")


def check_team_stage_filters_and_escalation_order(tmp_root):
    services = [
        make_service("svc-skill", team="app", escalation=["team:t1", "team:t2"]),
    ]
    engineers = [
        make_engineer("app_off", teams=["app"], skills=["special"], tools=["bash"],
                      oncall=False, hourly_cost_cents=1),
        make_engineer("app_noskill", teams=["app"], skills=[], tools=["bash"],
                      hourly_cost_cents=2),
        make_engineer("t1_notool", teams=["t1"], skills=["special"], tools=[],
                      hourly_cost_cents=3),
        make_engineer("t1_off", teams=["t1"], skills=["special"], tools=["bash"],
                      oncall=False, hourly_cost_cents=4),
        make_engineer("t2_ok", teams=["t2"], skills=["special"], tools=["bash"],
                      hourly_cost_cents=5),
    ]
    incidents = [
        make_incident("skill-ev", "svc-skill", "P1", "2025-01-01T12:00:00Z",
                      required_skills=["special"], required_tools=["bash"]),
    ]
    response = call_api(tmp_root, "team_skill_order", services, engineers, incidents)
    result = require_api_ok(response)
    require(len(result["assignments"]) == 1, "team skill fixture should assign")
    a = result["assignments"][0]
    require(a["stage"] == "team:t2", f"expected team:t2 stage, got {a['stage']}")
    require(a["primary"]["engineer_id"] == "t2_ok",
            f"expected t2_ok engineer, got {a['primary']['engineer_id']}")


def check_input_immutability_and_api_determinism(tmp_root):
    services = [make_service("svc-imm", team="app")]
    engineers = [
        make_engineer("e1", teams=["app"]),
        make_engineer("e2", teams=["app"], hourly_cost_cents=200),
    ]
    incidents = [
        make_incident("imm1", "svc-imm", "P1", "2025-01-01T10:00:00Z"),
        make_incident("imm2", "svc-imm", "P2", "2025-01-01T11:00:00Z"),
    ]
    response1 = call_api(tmp_root, "immut1", services, engineers, incidents)
    result1 = require_api_ok(response1)
    require(response1.get("unchanged") is True,
            "assign_incidents mutated at least one input object")

    response2 = call_api(tmp_root, "immut2", services, engineers, incidents)
    result2 = require_api_ok(response2)
    require(response2.get("unchanged") is True,
            "assign_incidents mutated inputs on second call")
    require(result1 == result2, "assign_incidents result is not deterministic")


def check_malformed_time(tmp_root):
    services = [make_service("svc-badtime", team="app")]
    engineers = [make_engineer("e1", teams=["app"])]
    incidents = [
        make_incident("bad-time", "svc-badtime", "P1", "definitely-not-a-timestamp",
                      required_tools=["bash"]),
    ]

    response = call_api(tmp_root, "bad_time_api", services, engineers, incidents)
    require(response.get("ok") is False, "malformed timestamp should raise")
    require(response.get("is_value_error") is True,
            f"malformed timestamp should raise ValueError, got {response.get('type')}")

    sp, ep, ip = write_fixture(tmp_root, "bad_time_cli", services, engineers, incidents)
    out_path = Path(tmp_root) / "bad_time_cli" / "should_not_exist.json"
    if out_path.exists():
        out_path.unlink()
    proc = run_cli([
        "plan",
        "--services", str(sp),
        "--engineers", str(ep),
        "--incidents", str(ip),
        "--out", str(out_path),
    ])
    require(proc.returncode == 2,
            f"malformed timestamp CLI should exit 2, got {proc.returncode}: {brief(proc.stderr)}")
    require(not out_path.exists(),
            "CLI wrote output file despite malformed timestamp failure")


def check_missing_config_fields(tmp_root):
    good_service = make_service("svc-missing", team="app")
    good_engineer = make_engineer("e1", teams=["app"])
    good_incident = make_incident("i1", "svc-missing", "P1", "2025-01-01T12:00:00Z")

    svc_missing = copy.deepcopy(good_service)
    del svc_missing["allowed_tools"]
    response = call_api(
        tmp_root,
        "missing_service_field",
        [svc_missing],
        [copy.deepcopy(good_engineer)],
        [copy.deepcopy(good_incident)],
    )
    require(response.get("ok") is False, "missing service field should raise")
    require(response.get("is_value_error") is True,
            f"missing service field should raise ValueError, got {response.get('type')}")

    eng_missing = copy.deepcopy(good_engineer)
    del eng_missing["max_concurrent"]
    response = call_api(
        tmp_root,
        "missing_engineer_field",
        [copy.deepcopy(good_service)],
        [eng_missing],
        [copy.deepcopy(good_incident)],
    )
    require(response.get("ok") is False, "missing engineer field should raise")
    require(response.get("is_value_error") is True,
            f"missing engineer field should raise ValueError, got {response.get('type')}")

    inc_missing = copy.deepcopy(good_incident)
    del inc_missing["required_skills"]
    response = call_api(
        tmp_root,
        "missing_incident_field",
        [copy.deepcopy(good_service)],
        [copy.deepcopy(good_engineer)],
        [inc_missing],
    )
    require(response.get("ok") is False, "missing incident field should raise")
    require(response.get("is_value_error") is True,
            f"missing incident field should raise ValueError, got {response.get('type')}")

    sp, ep, ip = write_fixture(
        tmp_root,
        "missing_field_cli",
        [copy.deepcopy(good_service)],
        [copy.deepcopy(eng_missing)],
        [copy.deepcopy(good_incident)],
    )
    out_path = Path(tmp_root) / "missing_field_cli" / "should_not_exist.json"
    if out_path.exists():
        out_path.unlink()
    proc = run_cli([
        "plan",
        "--services", str(sp),
        "--engineers", str(ep),
        "--incidents", str(ip),
        "--out", str(out_path),
    ])
    require(proc.returncode == 2,
            f"missing config field CLI should exit 2, got {proc.returncode}: {brief(proc.stderr)}")
    require(not out_path.exists(),
            "CLI wrote output file despite missing configuration field failure")


def check_pytest_suite():
    proc = run_cmd(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "tests"],
        cwd=WORKSPACE,
        timeout=180,
    )
    require(
        proc.returncode == 0,
        f"pytest failed with rc={proc.returncode}; "
        f"stdout={brief(proc.stdout)}; stderr={brief(proc.stderr)}",
    )


def main():
    (WORKSPACE / "data").mkdir(exist_ok=True)
    if not (WORKSPACE / "data" / "services.json").is_file():
        (WORKSPACE / "data" / "services.json").write_text(
            json.dumps([make_service("svc-sample")], ensure_ascii=False), encoding="utf-8"
        )
    if not (WORKSPACE / "data" / "engineers.json").is_file():
        (WORKSPACE / "data" / "engineers.json").write_text(
            json.dumps([make_engineer("eng-sample")], ensure_ascii=False), encoding="utf-8"
        )
    if not (WORKSPACE / "data" / "incidents.json").is_file():
        (WORKSPACE / "data" / "incidents.json").write_text(
            json.dumps([make_incident("inc-sample", "svc-sample")], ensure_ascii=False), encoding="utf-8"
        )
    with tempfile.TemporaryDirectory(prefix="incident_router_check_") as tmp_root:
        record("deliverables_present", check_deliverables)
        record("api_export_assign_incidents", lambda: check_api_export(tmp_root))
        record("base_cli_valid_json_schema", check_base_cli)
        record("repeat_run_byte_identical", check_repeat_byte_identical)
        record("cli_out_option", lambda: check_cli_out_option(tmp_root))
        record("base_inputs_unchanged", lambda: check_base_inputs_unchanged(tmp_root))
        record("timezone_hidden_a", lambda: check_timezone_hidden_a(tmp_root))
        record("timestamp_offset_normalization",
               lambda: check_timestamp_offset_normalization(tmp_root))
        record("cross_midnight_shift", lambda: check_cross_midnight_shift(tmp_root))
        record("p0_escalation_two_candidates",
               lambda: check_p0_escalation_two_candidates(tmp_root))
        record("p0_all_stages_insufficient",
               lambda: check_p0_all_stages_insufficient(tmp_root))
        record("tool_whitelist_and_tools_dedup",
               lambda: check_tool_whitelist_and_dedup(tmp_root))
        record("capacity_escalation_and_unassigned",
               lambda: check_capacity_escalation(tmp_root))
        record("selection_sort_occupancy_cost_id",
               lambda: check_selection_sort_key(tmp_root))
        record("processing_order_assignments",
               lambda: check_processing_order_assignments(tmp_root))
        record("processing_order_unassigned",
               lambda: check_processing_order_unassigned(tmp_root))
        record("manager_stage_skill_waiver_and_constraints",
               lambda: check_manager_stage(tmp_root))
        record("team_stage_filters_and_escalation_order",
               lambda: check_team_stage_filters_and_escalation_order(tmp_root))
        record("input_immutability_and_determinism",
               lambda: check_input_immutability_and_api_determinism(tmp_root))
        record("malformed_time_valueerror_and_exit2",
               lambda: check_malformed_time(tmp_root))
        record("missing_config_field_valueerror_and_exit2",
               lambda: check_missing_config_fields(tmp_root))
        record("pytest_suite", check_pytest_suite)

    passed = len(FAILURES) == 0
    final = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(final, ensure_ascii=False, separators=(",", ":")))
    return 0 if passed else 1


try:
    exit_code = main()
except BaseException as exc:
    final = {
        "pass": False,
        "checks": CHECKS,
        "failures": FAILURES + [f"top-level failure: {type(exc).__name__}: {exc}"],
    }
    print(json.dumps(final, ensure_ascii=False, separators=(",", ":")))
    sys.exit(1)
else:
    sys.exit(exit_code)
