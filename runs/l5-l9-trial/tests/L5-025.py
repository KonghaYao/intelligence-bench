#!/usr/bin/env python3
import copy
import json
import math
import os
import subprocess
import sys
import tempfile
import traceback

VALID_REASONS = {
    "no_matching_compute",
    "compliance_blocked",
    "compute_capacity_exhausted",
    "no_matching_storage",
    "storage_capacity_exhausted",
    "cost_or_sla_exceeded",
    "dependency_cycle",
    "dependency_failed",
}

CHECKS = []
FAILURES = []
TMP_ROOT = None
WORKSPACE = None
PLAN_FUNC = None


def record(name, passed, error=None):
    CHECKS.append({"name": name, "pass": bool(passed)})
    if not passed and error:
        FAILURES.append(f"{name}: {error}")


def run_check(name, fn):
    try:
        fn()
        record(name, True)
    except Exception as exc:
        detail = str(exc) or exc.__class__.__name__
        record(name, False, detail)


def approx(a, b, tol=1e-6):
    return abs(float(a) - float(b)) <= tol


def require(cond, msg):
    if not cond:
        raise AssertionError(msg)


def make_dataset(ds_id, home="us", size=1, classification="public", allowed=None):
    return {
        "id": ds_id,
        "home_region": home,
        "size_gb": size,
        "classification": classification,
        "allowed_regions": list(allowed) if allowed is not None else [home],
    }


def make_compute(
    cid,
    region="us",
    cpu=8,
    mem_gb=16,
    gpu_count=0,
    price=1,
    queue=0,
    speed=1,
    transfer=0,
    max_jobs=10,
    online=True,
):
    return {
        "kind": "compute",
        "id": cid,
        "region": region,
        "cpu": cpu,
        "mem_gb": mem_gb,
        "gpu_count": gpu_count,
        "price_cents_per_min": price,
        "queue_minutes": queue,
        "speed": speed,
        "transfer_cents_per_gb": transfer,
        "max_jobs": max_jobs,
        "online": online,
    }


def make_storage(
    sid,
    region="us",
    capacity_gb=100,
    used_gb=0,
    price=1,
    online=True,
):
    return {
        "kind": "storage",
        "id": sid,
        "region": region,
        "capacity_gb": capacity_gb,
        "used_gb": used_gb,
        "price_cents_per_gb": price,
        "online": online,
    }


def make_job(
    jid,
    inputs,
    output,
    priority=1,
    cpu=4,
    mem_gb=8,
    gpu_count=0,
    estimated=1,
    sla=100,
    max_cost=100000,
    depends_on=None,
):
    return {
        "id": jid,
        "priority": priority,
        "input_datasets": list(inputs),
        "output_dataset": output,
        "cpu": cpu,
        "mem_gb": mem_gb,
        "gpu_count": gpu_count,
        "estimated_minutes": estimated,
        "sla_minutes": sla,
        "max_cost_cents": max_cost,
        "depends_on": list(depends_on) if depends_on is not None else [],
    }


def subprocess_env():
    env = os.environ.copy()
    old_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        WORKSPACE
        if not old_pythonpath
        else WORKSPACE + os.pathsep + old_pythonpath
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_command(args, cwd=None, timeout=90):
    return subprocess.run(
        args,
        cwd=cwd or WORKSPACE,
        env=subprocess_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def write_fixture(datasets, resources, jobs):
    fixture_dir = tempfile.mkdtemp(prefix="fixture_", dir=TMP_ROOT)
    ds_path = os.path.join(fixture_dir, "datasets.json")
    res_path = os.path.join(fixture_dir, "resources.json")
    jobs_path = os.path.join(fixture_dir, "jobs.json")
    with open(ds_path, "w", encoding="utf-8") as f:
        json.dump(datasets, f)
    with open(res_path, "w", encoding="utf-8") as f:
        json.dump(resources, f)
    with open(jobs_path, "w", encoding="utf-8") as f:
        json.dump(jobs, f)
    return fixture_dir, ds_path, res_path, jobs_path


def run_cli_fixture(datasets, resources, jobs, use_out=False):
    fixture_dir, ds_path, res_path, jobs_path = write_fixture(
        datasets, resources, jobs
    )
    out_path = os.path.join(fixture_dir, "plan.json") if use_out else None
    args = [
        sys.executable,
        "-m",
        "etl_placement.cli",
        "plan",
        "--datasets",
        ds_path,
        "--resources",
        res_path,
        "--jobs",
        jobs_path,
    ]
    if out_path:
        args.extend(["--out", out_path])
    proc = run_command(args)
    file_bytes = None
    if out_path and os.path.exists(out_path):
        with open(out_path, "rb") as f:
            file_bytes = f.read()
    return {
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "parsed": None,
        "out_path": out_path,
        "file_bytes": file_bytes,
    }


def parse_cli_result(result):
    raw = result["file_bytes"] if result["file_bytes"] is not None else result["stdout"]
    require(raw is not None and raw.strip(), "CLI produced no JSON output")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise AssertionError(f"CLI output is not valid JSON: {exc}; raw={raw[:500]!r}")
    result["parsed"] = parsed
    return parsed


def require_plan_func():
    require(PLAN_FUNC is not None, "etl_placement.plan is unavailable")
    return PLAN_FUNC


def call_plan(datasets, resources, jobs):
    fn = require_plan_func()
    result = fn(copy.deepcopy(datasets), copy.deepcopy(resources), copy.deepcopy(jobs))
    require(isinstance(result, dict), "plan() must return a dict")
    return result


def validate_plan_shape(plan):
    require(isinstance(plan, dict), "plan result must be a dict")
    require("assignments" in plan and isinstance(plan["assignments"], list),
            "plan.assignments must be a list")
    require("unassigned" in plan and isinstance(plan["unassigned"], list),
            "plan.unassigned must be a list")

    seen = set()
    assigned_ids = set()
    unassigned_ids = set()

    required_assignment = {
        "job_id",
        "compute_id",
        "storage_id",
        "region",
        "input_datasets",
        "output_dataset",
        "runtime_minutes",
        "total_minutes",
        "cost_breakdown",
        "total_cost_cents",
    }
    for a in plan["assignments"]:
        require(isinstance(a, dict), "assignment must be a dict")
        missing = required_assignment - set(a.keys())
        require(not missing, f"assignment missing fields: {sorted(missing)}")
        jid = a["job_id"]
        require(jid not in seen, f"job appears more than once: {jid}")
        seen.add(jid)
        assigned_ids.add(jid)
        require(isinstance(a["input_datasets"], list), "input_datasets must be a list")
        require(isinstance(a["region"], str) and a["region"], "region must be nonempty")
        runtime = a["runtime_minutes"]
        require(isinstance(runtime, (int, float)), "runtime_minutes must be numeric")
        require(runtime >= 1, "runtime_minutes must be at least 1")
        require(approx(runtime, round(runtime)), "runtime_minutes must be an integer")
        require(isinstance(a["total_minutes"], (int, float)),
                "total_minutes must be numeric")
        cb = a["cost_breakdown"]
        require(isinstance(cb, dict), "cost_breakdown must be a dict")
        for key in ("compute_cents", "storage_cents", "transfer_cents"):
            require(key in cb, f"cost_breakdown missing {key}")
            require(isinstance(cb[key], (int, float)), f"{key} must be numeric")
        total = a["total_cost_cents"]
        require(isinstance(total, (int, float)), "total_cost_cents must be numeric")
        part_sum = cb["compute_cents"] + cb["storage_cents"] + cb["transfer_cents"]
        require(approx(part_sum, total),
                f"cost_breakdown sum {part_sum} != total_cost_cents {total}")

    for u in plan["unassigned"]:
        require(isinstance(u, dict), "unassigned entry must be a dict")
        require("job_id" in u and "reason" in u, "unassigned missing job_id/reason")
        jid = u["job_id"]
        require(jid not in seen, f"job appears more than once: {jid}")
        seen.add(jid)
        unassigned_ids.add(jid)
        require(u["reason"] in VALID_REASONS,
                f"unknown unassigned reason: {u['reason']}")

    require(not (assigned_ids & unassigned_ids),
            "a job is both assigned and unassigned")


def assignment_map(plan):
    return {a["job_id"]: a for a in plan["assignments"]}


def unassigned_map(plan):
    return {u["job_id"]: u["reason"] for u in plan["unassigned"]}


def reason_for_single_job(plan, jid):
    require(not plan["assignments"], "expected job to be unassigned")
    reasons = unassigned_map(plan)
    require(jid in reasons, f"missing unassigned entry for {jid}")
    return reasons[jid]


def main():
    global TMP_ROOT, WORKSPACE, PLAN_FUNC

    if len(sys.argv) != 2:
        print(json.dumps({
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }, ensure_ascii=False))
        return 1

    WORKSPACE = os.path.abspath(sys.argv[1])
    sys.dont_write_bytecode = True

    if not os.path.isdir(WORKSPACE):
        print(json.dumps({
            "pass": False,
            "checks": [],
            "failures": [f"workspace_dir does not exist: {WORKSPACE}"],
        }, ensure_ascii=False))
        return 1

    TMP_ROOT = tempfile.mkdtemp(prefix="etl_placement_check_")

    data_dir = os.path.join(WORKSPACE, "data")
    os.makedirs(data_dir, exist_ok=True)

    def _write_if_missing(name, value):
        path = os.path.join(data_dir, name)
        if not os.path.isfile(path):
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(value, handle, ensure_ascii=False, indent=2)

    _write_if_missing("datasets.json", [make_dataset("d_in"), make_dataset("d_out")])
    _write_if_missing("resources.json", [make_compute("compute-1"), make_storage("storage-1")])
    _write_if_missing("jobs.json", [make_job("j1", ["d_in"], "d_out")])

    # Import the exported plan API.
    def check_import():
        global PLAN_FUNC
        sys.path.insert(0, WORKSPACE)
        try:
            import etl_placement
        except Exception as exc:
            raise AssertionError(f"cannot import etl_placement: {exc}")
        require(hasattr(etl_placement, "plan"), "etl_placement.plan is not exported")
        require(callable(etl_placement.plan), "etl_placement.plan must be callable")
        PLAN_FUNC = etl_placement.plan

    run_check("package_exports_plan", check_import)

    # Baseline project data through the CLI.
    def check_baseline_cli_and_determinism():
        base_args = [
            sys.executable,
            "-m",
            "etl_placement.cli",
            "plan",
            "--datasets",
            "data/datasets.json",
            "--resources",
            "data/resources.json",
            "--jobs",
            "data/jobs.json",
        ]
        p1 = run_command(base_args)
        require(p1.returncode == 0,
                f"CLI exited {p1.returncode}; stderr={p1.stderr.decode(errors='replace')}")
        require(p1.stdout.strip(), "baseline CLI wrote no stdout")
        try:
            plan1 = json.loads(p1.stdout.decode("utf-8"))
        except Exception as exc:
            raise AssertionError(f"baseline stdout is not valid JSON: {exc}")
        validate_plan_shape(plan1)

        p2 = run_command(base_args)
        require(p2.returncode == 0,
                f"second CLI run exited {p2.returncode}")
        require(p1.stdout == p2.stdout,
                "repeated CLI stdout is not byte-for-byte identical")

        out_dir = tempfile.mkdtemp(prefix="baseline_out_", dir=TMP_ROOT)
        out1 = os.path.join(out_dir, "plan1.json")
        out2 = os.path.join(out_dir, "plan2.json")
        q1 = run_command(base_args + ["--out", out1])
        q2 = run_command(base_args + ["--out", out2])
        require(q1.returncode == 0, f"--out run exited {q1.returncode}")
        require(q2.returncode == 0, f"second --out run exited {q2.returncode}")
        require(os.path.isfile(out1), "--out did not create output file")
        require(os.path.isfile(out2), "second --out did not create output file")
        with open(out1, "rb") as f:
            b1 = f.read()
        with open(out2, "rb") as f:
            b2 = f.read()
        require(b1 == b2, "repeated --out files are not byte-for-byte identical")
        try:
            out_plan = json.loads(b1.decode("utf-8"))
        except Exception as exc:
            raise AssertionError(f"--out file is not valid JSON: {exc}")
        validate_plan_shape(out_plan)
        require(out_plan == plan1, "--out result differs semantically from stdout result")

    run_check("baseline_cli_json_and_determinism", check_baseline_cli_and_determinism)

    # Hidden A: PII compliance region lock.
    def pii_base():
        datasets = [
            make_dataset("din", "eu", 4, "pii", ["eu"]),
            make_dataset("dout", "eu", 3, "public", ["eu", "us"]),
        ]
        resources = [
            make_compute("c-eu", "eu", cpu=8, mem_gb=16, price=10,
                         speed=1, transfer=1, max_jobs=5),
            make_compute("c-us", "us", cpu=8, mem_gb=16, price=1,
                         speed=1, transfer=0, max_jobs=5),
            make_storage("s-eu", "eu", capacity_gb=50, price=2),
            make_storage("s-us", "us", capacity_gb=50, price=1),
        ]
        jobs = [
            make_job("j1", ["din"], "dout", cpu=4, mem_gb=8,
                     estimated=10, sla=100, max_cost=100000),
        ]
        return datasets, resources, jobs

    def check_pii_compliance():
        datasets, resources, jobs = pii_base()
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(len(plan["assignments"]) == 1 and not plan["unassigned"],
                f"expected one assignment, got {plan}")
        a = plan["assignments"][0]
        require(a["compute_id"] == "c-eu", "PII job did not select EU compute")
        require(a["storage_id"] == "s-eu", "PII job did not select EU storage")
        require(a["region"] == "eu", "PII job region must be eu")

    run_check("hidden_A_pii_region_lock", check_pii_compliance)

    def check_pii_eu_capacity_failure():
        datasets, resources, jobs = pii_base()
        for r in resources:
            if r["kind"] == "storage" and r["id"] == "s-eu":
                r["capacity_gb"] = 2  # less than output size 3
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(not plan["assignments"], "job must not fall back to US storage")
        require(reason_for_single_job(plan, "j1") == "storage_capacity_exhausted",
                f"unexpected reason: {plan['unassigned']}")

    run_check("hidden_A_pii_eu_capacity_exhausted", check_pii_eu_capacity_failure)

    def check_pii_conflicting_homes():
        datasets = [
            make_dataset("p1", "eu", 1, "pii", ["eu", "us"]),
            make_dataset("p2", "us", 1, "pii", ["eu", "us"]),
            make_dataset("out", "us", 1, "public", ["eu", "us"]),
        ]
        resources = [
            make_compute("c-eu", "eu", cpu=8, mem_gb=16),
            make_compute("c-us", "us", cpu=8, mem_gb=16),
            make_storage("s-eu", "eu"),
            make_storage("s-us", "us"),
        ]
        jobs = [
            make_job("j1", ["p1", "p2"], "out", cpu=4, mem_gb=8,
                     estimated=1, sla=100, max_cost=100000),
        ]
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(reason_for_single_job(plan, "j1") == "compliance_blocked",
                f"expected compliance_blocked, got {plan['unassigned']}")

    run_check("hidden_A_conflicting_pii_homes_blocked",
              check_pii_conflicting_homes)

    def check_cli_fixture_compliance():
        datasets, resources, jobs = pii_base()
        result = run_cli_fixture(datasets, resources, jobs, use_out=True)
        require(result["returncode"] == 0,
                f"CLI fixture failed: rc={result['returncode']}, "
                f"stderr={result['stderr'].decode(errors='replace')}")
        require(result["file_bytes"] is not None, "CLI --out did not create file")
        plan = parse_cli_result(result)
        validate_plan_shape(plan)
        require(len(plan["assignments"]) == 1, "CLI fixture expected one assignment")
        require(plan["assignments"][0]["region"] == "eu",
                "CLI fixture did not select EU region")

    run_check("cli_fixture_pii_execution", check_cli_fixture_compliance)

    # Hidden B: cost, SLA, ceil/runtime, breakdown.
    def cost_base(max_cost=1000, sla=12):
        datasets = [
            make_dataset("din", "us", 2, "public", ["us"]),
            make_dataset("dout", "us", 5, "public", ["us"]),
        ]
        resources = [
            make_compute("c-slow", "us", cpu=8, mem_gb=16, price=1,
                         queue=0, speed=0.5, transfer=0, max_jobs=5),
            make_compute("c-fast", "us", cpu=8, mem_gb=16, price=10,
                         queue=1, speed=4, transfer=0, max_jobs=5),
            make_compute("c-mid", "us", cpu=8, mem_gb=16, price=7,
                         queue=1, speed=2, transfer=0, max_jobs=5),
            make_storage("s1", "us", capacity_gb=100, price=2),
        ]
        jobs = [
            make_job("j1", ["din"], "dout", cpu=4, mem_gb=8,
                     estimated=10, sla=sla, max_cost=max_cost),
        ]
        return datasets, resources, jobs

    def check_cost_and_sla_selection():
        datasets, resources, jobs = cost_base()
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(len(plan["assignments"]) == 1, "expected one assignment")
        a = plan["assignments"][0]
        require(a["compute_id"] == "c-fast",
                f"expected cheapest SLA-feasible c-fast, got {a['compute_id']}")
        require(a["storage_id"] == "s1", "unexpected storage")
        require(a["runtime_minutes"] == 3,
                f"ceil(10/4) must be 3, got {a['runtime_minutes']}")
        require(a["total_minutes"] == 4,
                f"total minutes must be queue 1 + runtime 3 = 4, got {a['total_minutes']}")
        cb = a["cost_breakdown"]
        require(approx(cb["compute_cents"], 30),
                f"compute cents expected 30, got {cb['compute_cents']}")
        require(approx(cb["storage_cents"], 10),
                f"storage cents expected 10, got {cb['storage_cents']}")
        require(approx(cb["transfer_cents"], 0),
                f"transfer cents expected 0, got {cb['transfer_cents']}")
        require(approx(a["total_cost_cents"], 40),
                f"total cost expected 40, got {a['total_cost_cents']}")

    run_check("hidden_B_cost_sla_runtime_and_breakdown",
              check_cost_and_sla_selection)

    def check_max_cost_rejection():
        datasets, resources, jobs = cost_base(max_cost=39)
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(reason_for_single_job(plan, "j1") == "cost_or_sla_exceeded",
                f"expected cost_or_sla_exceeded, got {plan['unassigned']}")

    run_check("hidden_B_max_cost_boundary_rejection",
              check_max_cost_rejection)

    def check_runtime_minimum_one():
        datasets = [
            make_dataset("din", "us", 1, "public", ["us"]),
            make_dataset("dout", "us", 1, "public", ["us"]),
        ]
        resources = [
            make_compute("c1", "us", cpu=8, mem_gb=16, price=3,
                         queue=0, speed=100, transfer=0, max_jobs=5),
            make_storage("s1", "us", capacity_gb=10, price=1),
        ]
        jobs = [
            make_job("j1", ["din"], "dout", cpu=4, mem_gb=8,
                     estimated=1, sla=10, max_cost=1000),
        ]
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        a = plan["assignments"][0]
        require(a["runtime_minutes"] == 1,
                f"runtime must be clamped to at least 1, got {a['runtime_minutes']}")

    run_check("hidden_B_runtime_clamped_to_one", check_runtime_minimum_one)

    def check_transfer_breakdown():
        datasets = [
            make_dataset("din", "eu", 4, "public", ["eu", "us"]),
            make_dataset("dout", "eu", 2, "public", ["eu", "us"]),
        ]
        resources = [
            make_compute("c-us", "us", cpu=8, mem_gb=16, price=7,
                         queue=0, speed=2, transfer=5, max_jobs=5),
            make_storage("s-us", "us", capacity_gb=50, price=3),
        ]
        jobs = [
            make_job("j1", ["din"], "dout", cpu=4, mem_gb=8,
                     estimated=5, sla=100, max_cost=1000),
        ]
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        a = plan["assignments"][0]
        require(a["region"] == "us", "job should be assigned in us")
        require(a["runtime_minutes"] == 3, "ceil(5/2) must be 3")
        cb = a["cost_breakdown"]
        require(approx(cb["compute_cents"], 21),
                f"compute cost expected 21, got {cb['compute_cents']}")
        require(approx(cb["storage_cents"], 6),
                f"storage cost expected 6, got {cb['storage_cents']}")
        require(approx(cb["transfer_cents"], 30),
                f"transfer cost expected (4+2)*5=30, got {cb['transfer_cents']}")
        require(approx(a["total_cost_cents"], 57),
                f"total cost expected 57, got {a['total_cost_cents']}")

    run_check("hidden_B_cross_region_transfer_breakdown",
              check_transfer_breakdown)

    # Hidden C: dependency order, priority, cycles, failures, capacities.
    def dependency_fixture():
        datasets = [make_dataset("din", "us", 1, "public", ["us"])]
        for name in ("out_a", "out_b", "out_c", "out_d"):
            datasets.append(make_dataset(name, "us", 1, "public", ["us"]))
        resources = [
            make_compute("c1", "us", cpu=8, mem_gb=16, max_jobs=20),
            make_storage("s1", "us", capacity_gb=1000),
        ]
        jobs = [
            make_job("a", ["din"], "out_a", priority=2, depends_on=[]),
            make_job("b", ["din"], "out_b", priority=1, depends_on=[]),
            make_job("c", ["din"], "out_c", priority=1, depends_on=["b"]),
            make_job("d", ["din"], "out_d", priority=1, depends_on=[]),
        ]
        return datasets, resources, jobs

    def check_dependency_priority_order():
        datasets, resources, jobs = dependency_fixture()
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        order = [a["job_id"] for a in plan["assignments"]]
        require(order == ["b", "c", "d", "a"],
                f"expected order ['b','c','d','a'], got {order}")
        require(not plan["unassigned"], "all dependency jobs should be assigned")

    run_check("hidden_C_dependency_priority_and_input_order",
              check_dependency_priority_order)

    def check_dependency_cycle_and_blocked():
        datasets = [make_dataset("din", "us", 1, "public", ["us"])]
        for name in ("oa", "ob", "oc", "od"):
            datasets.append(make_dataset(name, "us", 1, "public", ["us"]))
        resources = [
            make_compute("c1", "us", cpu=8, mem_gb=16, max_jobs=20),
            make_storage("s1", "us", capacity_gb=100),
        ]
        jobs = [
            make_job("a", ["din"], "oa", depends_on=["b"]),
            make_job("b", ["din"], "ob", depends_on=["a"]),
            make_job("c", ["din"], "oc", depends_on=["a"]),
            make_job("d", ["din"], "od", depends_on=[]),
        ]
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        order = [a["job_id"] for a in plan["assignments"]]
        require(order == ["d"], f"independent job should be assigned, got {order}")
        unassigned = [(u["job_id"], u["reason"]) for u in plan["unassigned"]]
        expected = [
            ("a", "dependency_cycle"),
            ("b", "dependency_cycle"),
            ("c", "dependency_cycle"),
        ]
        require(unassigned == expected,
                f"expected {expected}, got {unassigned}")

    run_check("hidden_C_dependency_cycle", check_dependency_cycle_and_blocked)

    def check_dependency_failed():
        datasets = [
            make_dataset("din", "us", 1, "public", ["us"]),
            make_dataset("out_f", "us", 1, "public", ["us"]),
            make_dataset("out_child", "us", 1, "public", ["us"]),
        ]
        resources = [
            make_compute("c1", "us", cpu=4, mem_gb=8, max_jobs=10),
            make_storage("s1", "us", capacity_gb=100),
        ]
        jobs = [
            make_job("f", ["din"], "out_f", cpu=999, mem_gb=8),
            make_job("child", ["din"], "out_child", cpu=2, mem_gb=4,
                     depends_on=["f"]),
        ]
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(not plan["assignments"], "neither job should be assigned")
        unassigned = [(u["job_id"], u["reason"]) for u in plan["unassigned"]]
        expected = [
            ("f", "no_matching_compute"),
            ("child", "dependency_failed"),
        ]
        require(unassigned == expected,
                f"expected {expected}, got {unassigned}")

    run_check("hidden_C_dependency_failed", check_dependency_failed)

    def check_cumulative_storage_and_compute_slots():
        datasets = [make_dataset("din", "us", 1, "public", ["us"])]
        for i in (1, 2, 3):
            datasets.append(make_dataset(f"out{i}", "us", 6, "public", ["us"]))
        resources = [
            make_compute("c1", "us", cpu=8, mem_gb=16, price=10,
                         speed=1, max_jobs=3),
            make_storage("s1", "us", capacity_gb=10, used_gb=0, price=1),
            make_storage("s2", "us", capacity_gb=10, used_gb=0, price=2),
        ]
        jobs = [
            make_job("j1", ["din"], "out1", cpu=4, mem_gb=8),
            make_job("j2", ["din"], "out2", cpu=4, mem_gb=8),
            make_job("j3", ["din"], "out3", cpu=4, mem_gb=8),
        ]
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        amap = assignment_map(plan)
        require(set(amap) == {"j1", "j2"},
                f"expected j1,j2 assigned, got {list(amap)}")
        require(amap["j1"]["storage_id"] == "s1",
                "first job should pick cheaper s1")
        require(amap["j2"]["storage_id"] == "s2",
                "second job must account for cumulative reservation and pick s2")
        require(unassigned_map(plan).get("j3") == "storage_capacity_exhausted",
                f"j3 reason unexpected: {plan['unassigned']}")

        # Compute max_jobs exhaustion independently.
        datasets2 = [
            make_dataset("din2", "us", 1, "public", ["us"]),
            make_dataset("o1", "us", 1, "public", ["us"]),
            make_dataset("o2", "us", 1, "public", ["us"]),
        ]
        resources2 = [
            make_compute("only", "us", cpu=8, mem_gb=16, max_jobs=1),
            make_storage("st", "us", capacity_gb=100),
        ]
        jobs2 = [
            make_job("k1", ["din2"], "o1", cpu=2, mem_gb=2),
            make_job("k2", ["din2"], "o2", cpu=2, mem_gb=2),
        ]
        plan2 = call_plan(datasets2, resources2, jobs2)
        validate_plan_shape(plan2)
        require(len(plan2["assignments"]) == 1,
                "only one job should fit max_jobs=1")
        require(unassigned_map(plan2).get("k2") == "compute_capacity_exhausted",
                f"expected compute_capacity_exhausted, got {plan2['unassigned']}")

    run_check("hidden_C_cumulative_storage_and_max_jobs",
              check_cumulative_storage_and_compute_slots)

    # Hidden D: reason classification and priority.
    def base_reason_fixture(cpu=4, out_size=5, allowed=None, sla=100,
                            max_cost=100000):
        datasets = [
            make_dataset("din", "us", 1, "public", allowed or ["us"]),
            make_dataset("dout", "us", out_size, "public", allowed or ["us"]),
        ]
        resources = [
            make_compute("c1", "us", cpu=8, mem_gb=16, price=2,
                         queue=0, speed=1, transfer=0, max_jobs=10),
            make_storage("s1", "us", capacity_gb=100, price=1),
        ]
        jobs = [
            make_job("j1", ["din"], "dout", cpu=cpu, mem_gb=4,
                     estimated=1, sla=sla, max_cost=max_cost),
        ]
        return datasets, resources, jobs

    def check_reason_no_matching_compute():
        datasets, resources, jobs = base_reason_fixture(cpu=8)
        # Online compute is too small; an offline one would fit.
        resources[0]["cpu"] = 2
        resources.append(make_compute("offline", "us", cpu=100, mem_gb=100,
                                      online=False))
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(reason_for_single_job(plan, "j1") == "no_matching_compute",
                f"unexpected reason: {plan['unassigned']}")

    run_check("hidden_D_reason_no_matching_compute",
              check_reason_no_matching_compute)

    def check_reason_compliance_blocked():
        datasets, resources, jobs = base_reason_fixture(allowed=["eu"])
        # Compute exists and meets specs, but is only available in us.
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(reason_for_single_job(plan, "j1") == "compliance_blocked",
                f"unexpected reason: {plan['unassigned']}")

    run_check("hidden_D_reason_compliance_blocked",
              check_reason_compliance_blocked)

    def check_reason_compute_capacity_exhausted():
        datasets = [
            make_dataset("din", "us", 1, "public", ["us"]),
            make_dataset("o1", "us", 5, "public", ["us"]),
            make_dataset("o2", "us", 5, "public", ["us"]),
        ]
        resources = [
            make_compute("c1", "us", cpu=8, mem_gb=16, max_jobs=1),
            # Also exhausted for the second job, testing reason priority.
            make_storage("s1", "us", capacity_gb=5, price=1),
        ]
        jobs = [
            make_job("j1", ["din"], "o1", cpu=2, mem_gb=2),
            make_job("j2", ["din"], "o2", cpu=2, mem_gb=2),
        ]
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(len(plan["assignments"]) == 1, "first job should be assigned")
        require(unassigned_map(plan).get("j2") == "compute_capacity_exhausted",
                f"expected compute_capacity_exhausted priority, got {plan['unassigned']}")

    run_check("hidden_D_reason_compute_capacity_priority",
              check_reason_compute_capacity_exhausted)

    def check_reason_no_matching_storage():
        datasets, resources, jobs = base_reason_fixture(out_size=1)
        resources = [
            resources[0],  # matching compute in us
            make_storage("off-us", "us", capacity_gb=100, online=False),
            make_storage("online-eu", "eu", capacity_gb=100, online=True),
        ]
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(reason_for_single_job(plan, "j1") == "no_matching_storage",
                f"unexpected reason: {plan['unassigned']}")

    run_check("hidden_D_reason_no_matching_storage",
              check_reason_no_matching_storage)

    def check_reason_storage_capacity_exhausted():
        datasets, resources, jobs = base_reason_fixture(out_size=5)
        resources[1]["capacity_gb"] = 4
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(reason_for_single_job(plan, "j1") == "storage_capacity_exhausted",
                f"unexpected reason: {plan['unassigned']}")

    run_check("hidden_D_reason_storage_capacity_exhausted",
              check_reason_storage_capacity_exhausted)

    def check_reason_cost_or_sla():
        datasets, resources, jobs = base_reason_fixture(out_size=1, max_cost=0)
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(reason_for_single_job(plan, "j1") == "cost_or_sla_exceeded",
                f"cost limit reason unexpected: {plan['unassigned']}")

        datasets2, resources2, jobs2 = base_reason_fixture(out_size=1,
                                                           sla=1)
        resources2[0]["queue_minutes"] = 5
        plan2 = call_plan(datasets2, resources2, jobs2)
        validate_plan_shape(plan2)
        require(reason_for_single_job(plan2, "j1") == "cost_or_sla_exceeded",
                f"SLA limit reason unexpected: {plan2['unassigned']}")

    run_check("hidden_D_reason_cost_or_sla_exceeded", check_reason_cost_or_sla)

    def check_reason_priority_with_missing_compute():
        # No spec-matching compute while compliance is also impossible:
        # no_matching_compute must win.
        datasets, resources, jobs = base_reason_fixture(cpu=8, allowed=["eu"])
        resources[0]["cpu"] = 2
        plan = call_plan(datasets, resources, jobs)
        validate_plan_shape(plan)
        require(reason_for_single_job(plan, "j1") == "no_matching_compute",
                f"priority violation: {plan['unassigned']}")

    run_check("hidden_D_reason_priority_order",
              check_reason_priority_with_missing_compute)

    # Determinism and input immutability of exported plan().
    def check_plan_deterministic_and_pure():
        datasets, resources, jobs = dependency_fixture()
        d0 = copy.deepcopy(datasets)
        r0 = copy.deepcopy(resources)
        j0 = copy.deepcopy(jobs)
        fn = require_plan_func()
        p1 = fn(datasets, resources, jobs)
        require(datasets == d0, "plan() modified datasets input")
        require(resources == r0, "plan() modified resources input")
        require(jobs == j0, "plan() modified jobs input")
        p2 = fn(datasets, resources, jobs)
        require(p1 == p2, "plan() is not deterministic")
        validate_plan_shape(p1)

    run_check("plan_deterministic_and_does_not_mutate_inputs",
              check_plan_deterministic_and_pure)

    # Invalid configurations: API ValueError.
    def expect_value_error(datasets, resources, jobs, label):
        fn = require_plan_func()
        try:
            fn(copy.deepcopy(datasets), copy.deepcopy(resources),
               copy.deepcopy(jobs))
        except ValueError:
            return
        except Exception as exc:
            raise AssertionError(
                f"{label}: expected ValueError, got {exc.__class__.__name__}: {exc}"
            )
        raise AssertionError(f"{label}: expected ValueError, but no exception was raised")

    def check_invalid_config_value_errors():
        datasets, resources, jobs = pii_base()

        ds_missing = copy.deepcopy(datasets)
        del ds_missing[0]["classification"]
        expect_value_error(ds_missing, resources, jobs, "dataset missing field")

        res_zero_capacity = copy.deepcopy(resources)
        for r in res_zero_capacity:
            if r["kind"] == "storage":
                r["capacity_gb"] = 0
                break
        expect_value_error(datasets, res_zero_capacity, jobs,
                           "non-positive storage capacity")

        jobs_unknown_ds = copy.deepcopy(jobs)
        jobs_unknown_ds[0]["input_datasets"] = ["no_such_dataset"]
        expect_value_error(datasets, resources, jobs_unknown_ds,
                           "unknown input dataset")

        jobs_unknown_out = copy.deepcopy(jobs)
        jobs_unknown_out[0]["output_dataset"] = "no_such_output"
        expect_value_error(datasets, resources, jobs_unknown_out,
                           "unknown output dataset")

        jobs_missing = copy.deepcopy(jobs)
        del jobs_missing[0]["sla_minutes"]
        expect_value_error(datasets, resources, jobs_missing,
                           "job missing field")

    run_check("invalid_config_raises_value_error",
              check_invalid_config_value_errors)

    def check_cli_invalid_exit_and_no_output():
        datasets, resources, jobs = pii_base()
        for r in resources:
            if r["kind"] == "storage":
                r["capacity_gb"] = 0
                break
        result = run_cli_fixture(datasets, resources, jobs, use_out=True)
        require(result["returncode"] == 2,
                f"invalid CLI config exit code must be 2, got {result['returncode']}")
        require(not os.path.exists(result["out_path"]),
                "invalid CLI invocation must not write --out file")

    run_check("cli_invalid_exit_code_2_and_no_output",
              check_cli_invalid_exit_and_no_output)

    # Project tests.
    def check_project_pytest():
        tests_dir = os.path.join(WORKSPACE, "tests")
        require(os.path.isdir(tests_dir), "tests directory is missing")
        proc = run_command(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "tests",
            ],
            timeout=180,
        )
        require(
            proc.returncode == 0,
            "pytest failed: "
            + proc.stdout.decode(errors="replace")[-1500:]
            + " "
            + proc.stderr.decode(errors="replace")[-1500:],
        )

    run_check("project_pytest_suite", check_project_pytest)

    passed = all(c["pass"] for c in CHECKS) and not FAILURES
    output = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(output, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # Ultimate guard: always emit the required single-line JSON.
        FAILURES.append(f"unhandled check.py error: {exc}; {traceback.format_exc()}")
        print(json.dumps({
            "pass": False,
            "checks": CHECKS,
            "failures": FAILURES,
        }, ensure_ascii=False))
        sys.exit(1)
