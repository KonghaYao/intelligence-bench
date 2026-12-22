import copy
import io
import json
import math
import os
import subprocess
import sys
import tempfile
import traceback
from contextlib import redirect_stdout
from pathlib import Path


ROOT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd().resolve()
EXECUTE = None
CHECKS = []
FAILURES = []


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def provider(
    pid,
    capabilities,
    languages=None,
    concurrency=1,
    cost_cents_per_page=1,
    quota_pages=100,
    quality_score=0.5,
    speed_pages_per_min=1,
    retries=0,
    fallback=None,
    online=True,
    simulate_fail_count=0,
):
    return {
        "id": pid,
        "capabilities": list(capabilities),
        "languages": list(languages if languages is not None else ["any"]),
        "concurrency": concurrency,
        "cost_cents_per_page": cost_cents_per_page,
        "quota_pages": quota_pages,
        "quality_score": quality_score,
        "speed_pages_per_min": speed_pages_per_min,
        "retries": retries,
        "fallback": list(fallback if fallback is not None else []),
        "online": online,
        "simulate_fail_count": simulate_fail_count,
    }


def workflow(documents, steps, max_parallel=2, budget_cents=10000):
    return {
        "max_parallel": max_parallel,
        "budget_cents": budget_cents,
        "documents": documents,
        "steps": steps,
    }


def doc(doc_id, pages=1, language="en"):
    return {"id": doc_id, "pages": pages, "language": language}


def step(step_id, document, capability="work", priority=1, depends_on=None):
    return {
        "id": step_id,
        "document": document,
        "capability": capability,
        "priority": priority,
        "depends_on": list(depends_on if depends_on is not None else []),
    }


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def make_runner(fail_pids=None, calls=None, output_suffix="-out", fail_error="err"):
    fail_set = set(fail_pids or [])
    if calls is None:
        calls = []

    def runner(pid, request):
        calls.append(pid)
        if pid in fail_set:
            return {
                "ok": False,
                "output_key": None,
                "error": f"{pid}-{fail_error}",
            }
        return {
            "ok": True,
            "output_key": f"{pid}{output_suffix}",
            "error": None,
        }

    return runner, calls


def cli_env():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_cli(workflow_path, providers_path, out_path=None, timeout=60):
    cmd = [
        sys.executable,
        "-m",
        "docflow.cli",
        "run",
        "--workflow",
        str(workflow_path),
        "--providers",
        str(providers_path),
    ]
    if out_path is not None:
        cmd.extend(["--out", str(out_path)])
    return subprocess.run(
        cmd,
        cwd=str(ROOT),
        env=cli_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def max_overlap(intervals):
    if not intervals:
        return 0
    result = 0
    for point in {s for s, _ in intervals}:
        count = sum(1 for s, e in intervals if s <= point < e)
        if count > result:
            result = count
    return result


def validate_report_schema(report, wf):
    check(isinstance(report, dict), "report must be a JSON object")
    required = {
        "status",
        "steps",
        "unassigned",
        "total_cost_cents",
        "peak_parallel",
    }
    check(required.issubset(report.keys()), f"missing report keys: {required - set(report.keys())}")
    check(report["status"] in {"completed", "partial", "failed"}, "invalid report status")
    check(isinstance(report["steps"], list), "steps must be a list")
    check(isinstance(report["unassigned"], list), "unassigned must be a list")
    check(type(report["total_cost_cents"]) is int and report["total_cost_cents"] >= 0,
          "total_cost_cents must be a non-negative int")
    check(type(report["peak_parallel"]) is int and report["peak_parallel"] >= 0,
          "peak_parallel must be a non-negative int")

    wf_steps = wf["steps"]
    check(len(report["steps"]) == len(wf_steps), "steps count differs from workflow")
    input_ids = [s["id"] for s in wf_steps]
    output_ids = []
    success_count = 0
    total_step_cost = 0

    for item in report["steps"]:
        check(isinstance(item, dict), "step entry must be an object")
        keys = {
            "step_id",
            "status",
            "provider_id",
            "attempts",
            "start_minute",
            "end_minute",
            "cost_cents",
            "output_key",
        }
        check(keys.issubset(item.keys()), f"step entry missing keys: {keys - set(item.keys())}")
        check(isinstance(item["step_id"], str), "step_id must be a string")
        output_ids.append(item["step_id"])
        check(item["status"] in {"success", "failed", "skipped"}, "invalid step status")
        check(item["provider_id"] is None or isinstance(item["provider_id"], str),
              "provider_id must be string or null")
        check(isinstance(item["attempts"], list), "attempts must be a list")
        check(item["start_minute"] is None or type(item["start_minute"]) is int,
              "start_minute must be int or null")
        check(item["end_minute"] is None or type(item["end_minute"]) is int,
              "end_minute must be int or null")
        check(type(item["cost_cents"]) is int and item["cost_cents"] >= 0,
              "step cost_cents must be a non-negative int")
        check(item["output_key"] is None or isinstance(item["output_key"], str),
              "output_key must be string or null")

        for attempt in item["attempts"]:
            check(isinstance(attempt, dict), "attempt must be an object")
            check({"provider_id", "ok", "error"}.issubset(attempt.keys()),
                  "attempt missing required fields")
            check(isinstance(attempt["provider_id"], str), "attempt provider_id must be a string")
            check(type(attempt["ok"]) is bool, "attempt ok must be bool")
            check(attempt["error"] is None or isinstance(attempt["error"], str),
                  "attempt error must be string or null")

        total_step_cost += item["cost_cents"]

        if item["status"] == "success":
            success_count += 1
            check(isinstance(item["provider_id"], str), "successful step requires provider_id")
            check(isinstance(item["output_key"], str), "successful step requires output_key")
            check(type(item["start_minute"]) is int and type(item["end_minute"]) is int,
                  "successful step requires integer start/end")
            check(item["start_minute"] < item["end_minute"],
                  "successful step end_minute must exceed start_minute")
            check(len(item["attempts"]) >= 1 and item["attempts"][-1]["ok"] is True,
                  "successful step must end with an ok attempt")

    check(output_ids == input_ids, "steps must follow workflow input order")

    positions = {sid: i for i, sid in enumerate(input_ids)}
    unassigned_ids = []
    for entry in report["unassigned"]:
        check(isinstance(entry, dict), "unassigned entry must be an object")
        check({"step_id", "reason"}.issubset(entry.keys()), "unassigned entry missing fields")
        check(isinstance(entry["step_id"], str), "unassigned step_id must be string")
        check(isinstance(entry["reason"], str) and entry["reason"], "unassigned reason must be nonempty string")
        unassigned_ids.append(entry["step_id"])

    check(len(unassigned_ids) == len(set(unassigned_ids)), "duplicate unassigned entries")
    expected_unassigned = {s["step_id"] for s in report["steps"] if s["status"] != "success"}
    check(set(unassigned_ids) == expected_unassigned,
          "unassigned entries must correspond exactly to non-success steps")
    check(unassigned_ids == sorted(unassigned_ids, key=lambda x: positions[x]),
          "unassigned must follow workflow input order")

    if success_count == len(report["steps"]):
        expected_status = "completed"
    elif success_count == 0:
        expected_status = "failed"
    else:
        expected_status = "partial"
    check(report["status"] == expected_status,
          f"status {report['status']} does not match derived status {expected_status}")

    check(report["total_cost_cents"] == total_step_cost,
          "total_cost_cents must equal sum of step costs")

    by_id = {s["step_id"]: s for s in report["steps"]}
    wf_by_id = {s["id"]: s for s in wf_steps}
    for item in report["steps"]:
        if item["status"] != "success":
            continue
        for dep in wf_by_id[item["step_id"]].get("depends_on", []):
            dep_item = by_id[dep]
            check(dep_item["status"] == "success",
                  "a successful step cannot depend on a non-successful step")
            check(dep_item["end_minute"] <= item["start_minute"],
                  f"dependency timing violated: {dep}.end {dep_item['end_minute']} > "
                  f"{item['step_id']}.start {item['start_minute']}")


def validate_all_success_constraints(report, wf, providers):
    validate_report_schema(report, wf)
    check(all(s["status"] == "success" for s in report["steps"]),
          "expected all steps to succeed")

    intervals = [(s["start_minute"], s["end_minute"]) for s in report["steps"]]
    actual_peak = max_overlap(intervals)
    check(report["peak_parallel"] == actual_peak,
          f"peak_parallel {report['peak_parallel']} != actual overlap {actual_peak}")
    check(actual_peak <= wf["max_parallel"],
          f"global concurrency {actual_peak} exceeds max_parallel {wf['max_parallel']}")

    provider_map = {p["id"]: p for p in providers}
    by_provider = {}
    for item in report["steps"]:
        by_provider.setdefault(item["provider_id"], []).append(
            (item["start_minute"], item["end_minute"])
        )
    for pid, pid_intervals in by_provider.items():
        overlap = max_overlap(pid_intervals)
        limit = provider_map[pid]["concurrency"]
        check(overlap <= limit,
              f"provider {pid} concurrency {overlap} exceeds limit {limit}")


def run_check(name, fn):
    passed = False
    try:
        with redirect_stdout(io.StringIO()):
            fn()
        passed = True
    except Exception as exc:
        FAILURES.append(f"{name}: {exc}")
    CHECKS.append({"name": name, "pass": passed})


def check_import():
    check(EXECUTE is not None and callable(EXECUTE),
          "docflow.execute_workflow is missing or not callable")


def check_cli_real_data():
    wf_path = ROOT / "data" / "workflow.json"
    providers_path = ROOT / "data" / "providers.json"
    check(wf_path.is_file(), "data/workflow.json is missing")
    check(providers_path.is_file(), "data/providers.json is missing")

    wf = json.loads(wf_path.read_text(encoding="utf-8"))
    providers = json.loads(providers_path.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory(prefix="docflow_real_") as td:
        td_path = Path(td)
        out1 = td_path / "report1.json"
        out2 = td_path / "report2.json"

        r1 = run_cli(wf_path, providers_path, out1)
        check(r1.returncode == 0,
              f"real CLI failed with exit {r1.returncode}: {r1.stderr.strip()}")
        check(out1.is_file(), "CLI did not write --out report")
        raw1 = out1.read_bytes()
        report1 = json.loads(raw1.decode("utf-8"))
        validate_report_schema(report1, wf)

        for item in report1["steps"]:
            if item["status"] == "success":
                check(item["output_key"] == f"{item['provider_id']}:{item['step_id']}",
                      "default mock output_key must be '<provider_id>:<step_id>'")

        r2 = run_cli(wf_path, providers_path, out2)
        check(r2.returncode == 0,
              f"second real CLI run failed with exit {r2.returncode}: {r2.stderr.strip()}")
        raw2 = out2.read_bytes()
        check(raw1 == raw2, "repeat CLI runs did not produce byte-identical reports")

        stdout_run = run_cli(wf_path, providers_path, None)
        check(stdout_run.returncode == 0,
              f"stdout CLI run failed with exit {stdout_run.returncode}: {stdout_run.stderr.strip()}")
        stdout_report = json.loads(stdout_run.stdout)
        check(stdout_report == report1, "stdout output differs from --out report")


def check_timing_dependency_and_peak():
    wf = workflow(
        [doc("d_long", pages=5), doc("d_short", pages=1)],
        [
            step("sA", "d_long", priority=2),
            step("sB", "d_short", priority=1),
            step("sC", "d_long", priority=0, depends_on=["sA"]),
        ],
        max_parallel=2,
        budget_cents=10000,
    )
    providers = [
        provider(
            "P",
            ["work"],
            concurrency=2,
            cost_cents_per_page=1,
            quota_pages=100,
            speed_pages_per_min=2,
        )
    ]
    runner, calls = make_runner()
    report = EXECUTE(wf, providers, runner=runner)
    validate_all_success_constraints(report, wf, providers)

    by_id = {s["step_id"]: s for s in report["steps"]}
    check(by_id["sA"]["start_minute"] == 0, "sA should start at minute 0")
    check(by_id["sA"]["end_minute"] == 3, "ceil(5/2) duration must be 3")
    check(by_id["sB"]["start_minute"] == 0, "sB should start at minute 0")
    check(by_id["sB"]["end_minute"] == 1, "max(1, ceil(1/2)) duration must be 1")
    check(by_id["sC"]["start_minute"] >= by_id["sA"]["end_minute"],
          "dependent step must not start before dependency ends")
    check(by_id["sC"]["start_minute"] == 3, "sC should start at dependency completion minute 3")
    check(by_id["sC"]["end_minute"] == 6, "sC duration should be 3")
    check(report["peak_parallel"] == 2, "peak_parallel should be 2")
    check(calls == ["P", "P", "P"], "unexpected provider call count")
    check(report["total_cost_cents"] == 11, "total cost should be (5+1+5)*1 = 11")


def check_priority_and_global_limit():
    wf = workflow(
        [doc("d1"), doc("d2"), doc("d3")],
        [
            step("a", "d1", priority=2),
            step("b", "d2", priority=1),
            step("c", "d3", priority=1),
        ],
        max_parallel=1,
        budget_cents=1000,
    )
    providers = [
        provider(
            "P",
            ["work"],
            concurrency=5,
            cost_cents_per_page=1,
            quota_pages=100,
            speed_pages_per_min=1,
        )
    ]
    runner, _ = make_runner()
    report = EXECUTE(wf, providers, runner=runner)
    validate_all_success_constraints(report, wf, providers)
    by_id = {s["step_id"]: s for s in report["steps"]}
    check(by_id["b"]["start_minute"] == 0, "priority/input order should start b first")
    check(by_id["c"]["start_minute"] == 1, "input order should start c second")
    check(by_id["a"]["start_minute"] == 2, "higher numeric priority should start last")
    check(report["peak_parallel"] == 1, "peak_parallel should respect max_parallel=1")


def check_provider_concurrency():
    wf = workflow(
        [doc("d1", pages=2), doc("d2", pages=2), doc("d3", pages=2)],
        [
            step("s1", "d1"),
            step("s2", "d2"),
            step("s3", "d3"),
        ],
        max_parallel=3,
        budget_cents=1000,
    )
    providers = [
        provider(
            "P",
            ["work"],
            concurrency=1,
            cost_cents_per_page=1,
            quota_pages=100,
            speed_pages_per_min=1,
        ),
        provider(
            "Q",
            ["work"],
            concurrency=2,
            cost_cents_per_page=2,
            quota_pages=100,
            speed_pages_per_min=1,
        ),
    ]
    runner, _ = make_runner()
    report = EXECUTE(wf, providers, runner=runner)
    validate_all_success_constraints(report, wf, providers)

    by_id = {s["step_id"]: s for s in report["steps"]}
    check([by_id[x]["provider_id"] for x in ("s1", "s2", "s3")] == ["P", "Q", "Q"],
          "provider slot exhaustion did not route to Q correctly")
    check(all(by_id[x]["start_minute"] == 0 for x in ("s1", "s2", "s3")),
          "all three steps should start at minute 0")
    check(all(by_id[x]["end_minute"] == 2 for x in ("s1", "s2", "s3")),
          "all three steps should end at minute 2")
    check(report["peak_parallel"] == 3, "peak_parallel should be 3")
    check(report["total_cost_cents"] == 10, "total cost should be 2 + 4 + 4 = 10")


def check_provider_selection_order():
    base_docs = [doc("d1")]
    base_steps = [step("s1", "d1", capability="work")]

    p_cheap = provider("cheap", ["work"], cost_cents_per_page=1, quality_score=0.1)
    p_high = provider("z_high", ["work"], cost_cents_per_page=2, quality_score=0.9)
    p_low = provider("a_low", ["work"], cost_cents_per_page=2, quality_score=0.8)

    wf = workflow(base_docs, base_steps, max_parallel=1, budget_cents=1000)

    r1, _ = make_runner()
    report1 = EXECUTE(wf, [p_high, p_low, p_cheap], runner=r1)
    check(report1["steps"][0]["provider_id"] == "cheap",
          "lower cost must be preferred before quality")

    r2, _ = make_runner()
    report2 = EXECUTE(wf, [p_low, p_high], runner=r2)
    check(report2["steps"][0]["provider_id"] == "z_high",
          "higher quality must break equal-cost ties")

    p_b = provider("b", ["work"], cost_cents_per_page=3, quality_score=0.7)
    p_a = provider("a", ["work"], cost_cents_per_page=3, quality_score=0.7)
    r3, _ = make_runner()
    report3 = EXECUTE(wf, [p_b, p_a], runner=r3)
    check(report3["steps"][0]["provider_id"] == "a",
          "provider id ascending must break equal cost and quality")


def check_retry_fallback_and_attempts():
    wf = workflow(
        [doc("d1", pages=1)],
        [step("s1", "d1", capability="work")],
        max_parallel=1,
        budget_cents=100,
    )
    providers = [
        provider(
            "A",
            ["work"],
            concurrency=1,
            cost_cents_per_page=1,
            quota_pages=10,
            retries=1,
            fallback=["C"],
        ),
        provider(
            "B",
            ["work"],
            concurrency=1,
            cost_cents_per_page=2,
            quota_pages=10,
            retries=0,
        ),
        provider(
            "C",
            ["work"],
            concurrency=1,
            cost_cents_per_page=5,
            quota_pages=10,
            retries=0,
        ),
    ]
    runner, calls = make_runner(fail_pids={"A"}, output_suffix="-result")
    report = EXECUTE(wf, providers, runner=runner)
    validate_report_schema(report, wf)

    item = report["steps"][0]
    check(item["status"] == "success", "fallback provider should make step succeed")
    check(calls == ["A", "A", "C"],
          f"expected retries on A then fallback C, got {calls}")
    check([a["provider_id"] for a in item["attempts"]] == ["A", "A", "C"],
          "attempts provider sequence is wrong")
    check([a["ok"] for a in item["attempts"]] == [False, False, True],
          "attempts ok sequence is wrong")
    check(item["attempts"][0]["error"] == "A-err" and
          item["attempts"][1]["error"] == "A-err",
          "failed attempt error text was not preserved")
    check(item["attempts"][2]["error"] is None,
          "successful attempt error should be null")
    check(item["provider_id"] == "C", "final provider_id should be C")
    check(item["output_key"] == "C-result", "runner output_key was not preserved")
    check(item["cost_cents"] == 5, "successful fallback cost should be 5")
    check(report["total_cost_cents"] == 5, "failed attempts must not add budget cost")
    check(report["peak_parallel"] == 1, "single-step retry simulation peak should be 1")


def check_no_duplicate_fallback_combination():
    wf = workflow(
        [doc("d1")],
        [step("s1", "d1")],
        max_parallel=1,
        budget_cents=100,
    )
    providers = [
        provider(
            "A",
            ["work"],
            cost_cents_per_page=1,
            quota_pages=10,
            retries=0,
            fallback=["B"],
        ),
        provider(
            "B",
            ["work"],
            cost_cents_per_page=2,
            quota_pages=10,
            retries=0,
            fallback=["A"],
        ),
    ]
    runner, calls = make_runner(fail_pids={"A", "B"})
    report = EXECUTE(wf, providers, runner=runner)
    validate_report_schema(report, wf)
    item = report["steps"][0]
    reason = {u["step_id"]: u["reason"] for u in report["unassigned"]}
    check(item["status"] == "failed", "all failed attempts should fail the step")
    check(calls == ["A", "B"], f"provider combination repeated: {calls}")
    check([a["provider_id"] for a in item["attempts"]] == ["A", "B"],
          "fallback cycle produced duplicate attempts")
    check(reason["s1"] == "all_providers_failed",
          "all-failed step reason must be all_providers_failed")
    check(report["total_cost_cents"] == 0,
          "failed calls must not contribute to total cost")


def check_fallback_eligibility_filtering():
    wf = workflow(
        [doc("d1", pages=1)],
        [step("s1", "d1")],
        max_parallel=1,
        budget_cents=100,
    )
    providers = [
        provider(
            "A",
            ["work"],
            cost_cents_per_page=1,
            quota_pages=10,
            retries=0,
            fallback=["B", "C"],
        ),
        provider(
            "B",
            ["work"],
            cost_cents_per_page=2,
            quota_pages=0,
            retries=0,
        ),
        provider(
            "C",
            ["work"],
            cost_cents_per_page=3,
            quota_pages=10,
            retries=0,
        ),
    ]
    runner, calls = make_runner(fail_pids={"A"})
    report = EXECUTE(wf, providers, runner=runner)
    validate_report_schema(report, wf)
    item = report["steps"][0]
    check(item["status"] == "success", "eligible fallback C should succeed")
    check(calls == ["A", "C"], f"ineligible fallback B must be skipped, got {calls}")
    check(item["provider_id"] == "C", "final provider should be C")


def check_quota_failed_attempts_and_successes():
    wf1 = workflow(
        [doc("d1", pages=3)],
        [step("s1", "d1")],
        max_parallel=1,
        budget_cents=100,
    )
    providers1 = [
        provider(
            "A",
            ["work"],
            cost_cents_per_page=1,
            quota_pages=6,
            retries=5,
            fallback=["B"],
        ),
        provider(
            "B",
            ["work"],
            cost_cents_per_page=2,
            quota_pages=10,
            retries=0,
        ),
    ]
    runner1, calls1 = make_runner(fail_pids={"A"})
    report1 = EXECUTE(wf1, providers1, runner=runner1)
    validate_report_schema(report1, wf1)
    item1 = report1["steps"][0]
    check(item1["status"] == "success", "B should succeed after A exhausts quota")
    check(calls1 == ["A", "A", "B"],
          f"failed attempts must consume quota and stop A after 2 calls, got {calls1}")
    check([a["provider_id"] for a in item1["attempts"]] == ["A", "A", "B"],
          "quota-limited attempt sequence is wrong")
    check(report1["total_cost_cents"] == 6,
          "only B's successful cost (3 pages * 2) should count")

    wf2 = workflow(
        [doc("d1", pages=3)],
        [step("s1", "d1")],
        max_parallel=1,
        budget_cents=100,
    )
    providers2 = [
        provider(
            "P",
            ["work"],
            cost_cents_per_page=1,
            quota_pages=2,
            retries=0,
        )
    ]
    runner2, calls2 = make_runner()
    report2 = EXECUTE(wf2, providers2, runner=runner2)
    validate_report_schema(report2, wf2)
    reason2 = {u["step_id"]: u["reason"] for u in report2["unassigned"]}
    check(calls2 == [], "quota-exhausted initial step must not invoke runner")
    check(reason2["s1"] == "quota_exhausted",
          "quota_pages < document pages must yield quota_exhausted")

    wf3 = workflow(
        [doc("d1", pages=3), doc("d2", pages=3)],
        [step("s1", "d1"), step("s2", "d2")],
        max_parallel=1,
        budget_cents=1000,
    )
    providers3 = [
        provider(
            "P",
            ["work"],
            concurrency=1,
            cost_cents_per_page=1,
            quota_pages=5,
            retries=0,
        )
    ]
    runner3, calls3 = make_runner()
    report3 = EXECUTE(wf3, providers3, runner=runner3)
    validate_report_schema(report3, wf3)
    by_id3 = {s["step_id"]: s for s in report3["steps"]}
    reason3 = {u["step_id"]: u["reason"] for u in report3["unassigned"]}
    check(by_id3["s1"]["status"] == "success", "first successful step should consume quota")
    check(by_id3["s2"]["status"] != "success", "second step should exceed remaining quota")
    check(reason3["s2"] == "quota_exhausted",
          "second step should be quota_exhausted after prior success consumes quota")
    check(calls3 == ["P"], "quota exhaustion must prevent the second runner call")


def check_budget_rules_and_reasons():
    wf_budget_only = workflow(
        [doc("d1", pages=2)],
        [step("s1", "d1")],
        max_parallel=1,
        budget_cents=5,
    )
    providers_budget_only = [
        provider(
            "P",
            ["work"],
            cost_cents_per_page=3,
            quota_pages=10,
            retries=0,
        )
    ]
    runner1, calls1 = make_runner()
    report1 = EXECUTE(wf_budget_only, providers_budget_only, runner=runner1)
    validate_report_schema(report1, wf_budget_only)
    reason1 = {u["step_id"]: u["reason"] for u in report1["unassigned"]}
    check(calls1 == [], "budget-ineligible provider must not be invoked")
    check(reason1["s1"] == "budget_exhausted",
          "cost above remaining budget must yield budget_exhausted")

    wf_failure_free = workflow(
        [doc("d1", pages=2)],
        [step("s1", "d1")],
        max_parallel=1,
        budget_cents=16,
    )
    providers_failure_free = [
        provider(
            "A",
            ["work"],
            cost_cents_per_page=5,
            quota_pages=10,
            retries=0,
            fallback=["B"],
        ),
        provider(
            "B",
            ["work"],
            cost_cents_per_page=6,
            quota_pages=10,
            retries=0,
        ),
    ]
    runner2, calls2 = make_runner(fail_pids={"A"})
    report2 = EXECUTE(wf_failure_free, providers_failure_free, runner=runner2)
    validate_report_schema(report2, wf_failure_free)
    check(calls2 == ["A", "B"], "fallback B should run after A fails")
    check(report2["steps"][0]["status"] == "success", "B should fit after failed A is free")
    check(report2["total_cost_cents"] == 12,
          "failed A must not consume budget; B success cost should be 12")

    wf_cumulative = workflow(
        [doc("d1", pages=2), doc("d2", pages=2)],
        [step("s1", "d1"), step("s2", "d2")],
        max_parallel=1,
        budget_cents=5,
    )
    providers_cumulative = [
        provider(
            "P",
            ["work"],
            concurrency=1,
            cost_cents_per_page=2,
            quota_pages=100,
            retries=0,
        )
    ]
    runner3, calls3 = make_runner()
    report3 = EXECUTE(wf_cumulative, providers_cumulative, runner=runner3)
    validate_report_schema(report3, wf_cumulative)
    by_id3 = {s["step_id"]: s for s in report3["steps"]}
    reason3 = {u["step_id"]: u["reason"] for u in report3["unassigned"]}
    check(by_id3["s1"]["status"] == "success", "first step should fit budget")
    check(by_id3["s2"]["status"] != "success", "second step must not fit remaining budget")
    check(reason3["s2"] == "budget_exhausted",
          "second step reason should be budget_exhausted")
    check(report3["total_cost_cents"] == 4, "total cost should equal first step cost 4")
    check(calls3 == ["P"], "second budget-exhausted step must not call provider")


def check_concurrent_budget_never_exceeded():
    wf = workflow(
        [doc("d1", pages=1), doc("d2", pages=1)],
        [step("s1", "d1"), step("s2", "d2")],
        max_parallel=2,
        budget_cents=10,
    )
    providers = [
        provider(
            "P",
            ["work"],
            concurrency=2,
            cost_cents_per_page=6,
            quota_pages=10,
            retries=0,
        )
    ]
    runner, calls = make_runner()
    report = EXECUTE(wf, providers, runner=runner)
    validate_report_schema(report, wf)
    check(report["total_cost_cents"] <= wf["budget_cents"],
          "total successful cost exceeded budget under concurrent readiness")
    successful = [s for s in report["steps"] if s["status"] == "success"]
    check(len(successful) == 1,
          f"exactly one 6-cent step should fit budget 10, got {len(successful)} successful")
    reason = {u["step_id"]: u["reason"] for u in report["unassigned"]}
    failed_ids = [s["step_id"] for s in report["steps"] if s["status"] != "success"]
    check(len(failed_ids) == 1 and reason[failed_ids[0]] == "budget_exhausted",
          "second concurrent step should be budget_exhausted")
    check(len(calls) == 1,
          "budget reservation/accounting must prevent invoking the second over-budget step")


def check_no_capable_and_partial_status():
    wf = workflow(
        [doc("d1", pages=1, language="en")],
        [
            step("s_cap", "d1", capability="missing_cap", priority=1),
            step("s_lang", "d1", capability="lang_cap", priority=2),
            step("s_off", "d1", capability="off_cap", priority=3),
            step("s_ok", "d1", capability="ok_cap", priority=4),
        ],
        max_parallel=4,
        budget_cents=1000,
    )
    providers = [
        provider(
            "p_lang",
            ["lang_cap"],
            languages=["fr"],
            quota_pages=10,
            online=True,
        ),
        provider(
            "p_off",
            ["off_cap"],
            languages=["any"],
            quota_pages=10,
            online=False,
        ),
        provider(
            "p_ok",
            ["ok_cap"],
            languages=["en"],
            quota_pages=10,
            online=True,
        ),
    ]
    runner, calls = make_runner()
    report = EXECUTE(wf, providers, runner=runner)
    validate_report_schema(report, wf)

    by_id = {s["step_id"]: s for s in report["steps"]}
    reason = {u["step_id"]: u["reason"] for u in report["unassigned"]}
    check(by_id["s_ok"]["status"] == "success",
          "exact language match provider should succeed")
    check(reason["s_cap"] == "no_capable_provider",
          "unsupported capability must yield no_capable_provider")
    check(reason["s_lang"] == "no_capable_provider",
          "unsupported language must yield no_capable_provider")
    check(reason["s_off"] == "no_capable_provider",
          "offline provider must yield no_capable_provider")
    check(report["status"] == "partial",
          "one success plus failures must yield partial status")
    check(calls == ["p_ok"], f"only p_ok should be called, got {calls}")


def check_dependency_failed_and_cycle_reasons():
    wf_dep = workflow(
        [doc("d1")],
        [
            step("s1", "d1", capability="missing"),
            step("s2", "d1", capability="available", depends_on=["s1"]),
        ],
        max_parallel=2,
        budget_cents=100,
    )
    providers_dep = [
        provider("P", ["available"], quota_pages=10, online=True)
    ]
    runner1, calls1 = make_runner()
    report1 = EXECUTE(wf_dep, providers_dep, runner=runner1)
    validate_report_schema(report1, wf_dep)
    by_id1 = {s["step_id"]: s for s in report1["steps"]}
    reason1 = {u["step_id"]: u["reason"] for u in report1["unassigned"]}
    check(reason1["s1"] == "no_capable_provider",
          "missing capability step should be no_capable_provider")
    check(by_id1["s2"]["status"] == "skipped",
          "dependent of failed step should be skipped")
    check(reason1["s2"] == "dependency_failed",
          "dependent of failed step should be dependency_failed")
    check(calls1 == [], "dependent step must not execute after dependency failure")
    check(report1["status"] == "failed", "all unsuccessful workflow should be failed")

    wf_cycle = workflow(
        [doc("d1")],
        [
            step("c1", "d1", capability="available", depends_on=["c2"]),
            step("c2", "d1", capability="available", depends_on=["c1"]),
        ],
        max_parallel=2,
        budget_cents=100,
    )
    providers_cycle = [
        provider("P", ["available"], quota_pages=10, online=True)
    ]
    runner2, calls2 = make_runner()
    report2 = EXECUTE(wf_cycle, providers_cycle, runner=runner2)
    validate_report_schema(report2, wf_cycle)
    reason2 = {u["step_id"]: u["reason"] for u in report2["unassigned"]}
    check(reason2.get("c1") == "dependency_cycle",
          "c1 in dependency cycle must be dependency_cycle")
    check(reason2.get("c2") == "dependency_cycle",
          "c2 in dependency cycle must be dependency_cycle")
    check(calls2 == [], "cycle steps must not invoke providers")
    check(report2["status"] == "failed", "cycle-only workflow should be failed")


def check_validation_and_cli_failure():
    check(EXECUTE is not None, "execute_workflow unavailable")
    raised_value_error = False
    try:
        EXECUTE({}, [])
    except ValueError:
        raised_value_error = True
    except Exception as exc:
        raise AssertionError(f"invalid workflow raised {type(exc).__name__}, expected ValueError")
    check(raised_value_error, "invalid workflow must raise ValueError")

    with tempfile.TemporaryDirectory(prefix="docflow_bad_") as td:
        td_path = Path(td)

        bad_json = td_path / "bad.json"
        good_providers = td_path / "providers.json"
        bad_json.write_text("{not valid json", encoding="utf-8")
        write_json(good_providers, [])

        out1 = td_path / "must_not_exist_1.json"
        r1 = run_cli(bad_json, good_providers, out1)
        check(r1.returncode == 2,
              f"malformed JSON should exit 2, got {r1.returncode}")
        check(bool(r1.stderr.strip()), "malformed JSON should write an error to stderr")
        check(not out1.exists(), "failed malformed-JSON run must not write output report")

        invalid_wf = td_path / "invalid_workflow.json"
        write_json(invalid_wf, {})
        out2 = td_path / "must_not_exist_2.json"
        r2 = run_cli(invalid_wf, good_providers, out2)
        check(r2.returncode == 2,
              f"invalid workflow structure should exit 2, got {r2.returncode}")
        check(bool(r2.stderr.strip()), "invalid workflow should write an error to stderr")
        check(not out2.exists(), "failed invalid-workflow run must not write output report")

        missing = td_path / "does_not_exist.json"
        out3 = td_path / "must_not_exist_3.json"
        r3 = run_cli(missing, good_providers, out3)
        check(r3.returncode == 2,
              f"missing workflow file should exit 2, got {r3.returncode}")
        check(not out3.exists(), "failed missing-file run must not write output report")


def check_no_mutation_and_determinism():
    wf = workflow(
        [doc("d1", pages=2), doc("d2", pages=1)],
        [
            step("s1", "d1", priority=2),
            step("s2", "d2", priority=1),
            step("s3", "d1", priority=1, depends_on=["s1"]),
        ],
        max_parallel=2,
        budget_cents=1000,
    )
    providers = [
        provider(
            "P",
            ["work"],
            concurrency=2,
            cost_cents_per_page=1,
            quota_pages=100,
            speed_pages_per_min=1,
        ),
        provider(
            "Q",
            ["work"],
            concurrency=1,
            cost_cents_per_page=2,
            quota_pages=100,
            speed_pages_per_min=2,
        ),
    ]
    original_wf = copy.deepcopy(wf)
    original_providers = copy.deepcopy(providers)

    runner1, _ = make_runner()
    report1 = EXECUTE(wf, providers, runner=runner1)
    check(wf == original_wf, "execute_workflow mutated workflow input")
    check(providers == original_providers, "execute_workflow mutated providers input")

    runner2, _ = make_runner()
    report2 = EXECUTE(wf, providers, runner=runner2)
    check(wf == original_wf, "second execute_workflow mutated workflow input")
    check(providers == original_providers, "second execute_workflow mutated providers input")
    check(report1 == report2, "same inputs produced different reports across runs")


def check_default_mock_runner():
    wf = workflow(
        [doc("d1", pages=1)],
        [step("s1", "d1", capability="work")],
        max_parallel=1,
        budget_cents=100,
    )
    mock_pid = "mock_check_unique_provider_7f3a"
    providers = [
        provider(
            mock_pid,
            ["work"],
            concurrency=1,
            cost_cents_per_page=2,
            quota_pages=10,
            retries=1,
            simulate_fail_count=1,
            speed_pages_per_min=1,
        )
    ]
    report = EXECUTE(wf, providers)
    validate_report_schema(report, wf)
    item = report["steps"][0]
    check(item["status"] == "success", "default mock runner should recover on retry")
    check(len(item["attempts"]) == 2,
          "simulate_fail_count=1 with retries=1 should create two attempts")
    check(item["attempts"][0]["ok"] is False and item["attempts"][1]["ok"] is True,
          "mock failure must occur before retry success")
    check(item["output_key"] == f"{mock_pid}:s1",
          "mock success output_key must be '<provider_id>:<step_id>'")
    check(item["provider_id"] == mock_pid, "mock provider_id mismatch")
    check(item["cost_cents"] == 2, "mock success cost should be 2 cents")


def check_pytest_suite():
    tests_dir = ROOT / "tests"
    check(tests_dir.is_dir(), "tests directory is missing")
    env = cli_env()
    env["PYTEST_ADDOPTS"] = ""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests",
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    check(result.returncode == 0,
          f"pytest failed with exit {result.returncode}: {result.stderr.strip()} "
          f"{result.stdout.strip()}")


def main():
    global EXECUTE
    sys.dont_write_bytecode = True
    data_dir = ROOT / "data"
    data_dir.mkdir(exist_ok=True)
    if not (data_dir / "providers.json").is_file():
        write_json(
            data_dir / "providers.json",
            [
                provider(
                    "sample-provider",
                    ["work"],
                    languages=["en"],
                    concurrency=1,
                    cost_cents_per_page=1,
                    quota_pages=10,
                    quality_score=0.9,
                    speed_pages_per_min=1,
                    retries=0,
                )
            ],
        )
    if not (data_dir / "workflow.json").is_file():
        write_json(
            data_dir / "workflow.json",
            workflow([doc("d1")], [step("s1", "d1")], max_parallel=1, budget_cents=100),
        )
    mock_path = ROOT / "mock_providers.py"
    if not mock_path.is_file():
        mock_path.write_text(
            '''"""Minimal mock provider used by the synthesized acceptance check."""
_calls = {}


def run(provider_id, request):
    call_index = _calls.get(provider_id, 0) + 1
    _calls[provider_id] = call_index
    fail_count = 0
    step_id = ""
    if isinstance(request, dict):
        if "simulate_fail_count" in request:
            try:
                fail_count = int(request.get("simulate_fail_count") or 0)
            except (TypeError, ValueError):
                fail_count = 0
        elif isinstance(request.get("provider"), dict):
            try:
                fail_count = int(request["provider"].get("simulate_fail_count") or 0)
            except (TypeError, ValueError):
                fail_count = 0
        step_id = request.get("step_id") or request.get("id") or ""
    if call_index <= fail_count:
        return {"ok": False, "output_key": None, "error": "simulated failure"}
    return {"ok": True, "output_key": f"{provider_id}:{step_id}", "error": None}
''',
            encoding="utf-8",
        )
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    try:
        with redirect_stdout(io.StringIO()):
            import docflow
        EXECUTE = getattr(docflow, "execute_workflow", None)
    except Exception as exc:
        FAILURES.append(f"import docflow: {type(exc).__name__}: {exc}")
        EXECUTE = None

    run_check("package_import", check_import)
    run_check("cli_real_data_and_byte_determinism", check_cli_real_data)
    run_check("timing_dependency_and_peak", check_timing_dependency_and_peak)
    run_check("priority_and_global_concurrency", check_priority_and_global_limit)
    run_check("provider_concurrency", check_provider_concurrency)
    run_check("provider_selection_order", check_provider_selection_order)
    run_check("retry_fallback_attempts", check_retry_fallback_and_attempts)
    run_check("no_duplicate_fallback_combination", check_no_duplicate_fallback_combination)
    run_check("fallback_eligibility_filtering", check_fallback_eligibility_filtering)
    run_check("quota_failed_and_successful_attempts", check_quota_failed_attempts_and_successes)
    run_check("budget_rules_and_reasons", check_budget_rules_and_reasons)
    run_check("concurrent_budget_never_exceeded", check_concurrent_budget_never_exceeded)
    run_check("no_capable_and_partial_status", check_no_capable_and_partial_status)
    run_check("dependency_failed_and_cycle_reasons", check_dependency_failed_and_cycle_reasons)
    run_check("validation_and_cli_failure", check_validation_and_cli_failure)
    run_check("no_mutation_and_determinism", check_no_mutation_and_determinism)
    run_check("default_mock_runner", check_default_mock_runner)
    run_check("pytest_suite", check_pytest_suite)

    passed = all(item["pass"] for item in CHECKS) and not FAILURES
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False))
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        CHECKS.append({"name": "fatal_check_harness_error", "pass": False})
        FAILURES.append(
            f"fatal_check_harness_error: {type(exc).__name__}: {exc}\n"
            f"{traceback.format_exc()}"
        )
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        sys.exit(1)
