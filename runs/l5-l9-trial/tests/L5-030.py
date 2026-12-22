#!/usr/bin/env python3
import sys

sys.dont_write_bytecode = True

import copy
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path

RES_RANK = {"720p": 1, "1080p": 2, "4k": 3}
VALID_REASONS = {
    "no_matching_node",
    "no_matching_storage",
    "sla_infeasible",
    "storage_capacity_exhausted",
    "cost_exceeded",
}


def require(cond, msg):
    if not cond:
        raise AssertionError(msg)


def is_int(v):
    return type(v) is int


def make_node(
    node_id,
    region="r1",
    codecs=None,
    resolution="1080p",
    gpu=0,
    cpu=8,
    bandwidth=100,
    speed=1.0,
    concurrency=1,
    price=10,
    online=True,
):
    return {
        "id": node_id,
        "region": region,
        "supported_codecs": list(codecs) if codecs is not None else ["h264"],
        "max_resolution": resolution,
        "gpu_count": gpu,
        "cpu_cores": cpu,
        "bandwidth_mbps": bandwidth,
        "speed_factor": speed,
        "max_concurrent_jobs": concurrency,
        "price_cents_per_min": price,
        "online": online,
    }


def make_storage(
    storage_id,
    region="r1",
    capacity=100,
    used=0,
    price=1,
    online=True,
):
    return {
        "id": storage_id,
        "region": region,
        "capacity_gb": capacity,
        "used_gb": used,
        "price_cents_per_gb": price,
        "online": online,
    }


def make_job(
    job_id,
    codec="h264",
    resolution="720p",
    gpu=False,
    bandwidth=50,
    cpu=4,
    output_size=1,
    source_size=1,
    estimated=10,
    arrival=0,
    deadline=100,
    max_cost=100000,
    priority=1,
    allowed=None,
):
    return {
        "id": job_id,
        "codec": codec,
        "resolution": resolution,
        "gpu_required": gpu,
        "min_bandwidth_mbps": bandwidth,
        "cpu_cores": cpu,
        "source_size_gb": source_size,
        "output_size_gb": output_size,
        "estimated_minutes": estimated,
        "arrival_minute": arrival,
        "deadline_minute": deadline,
        "max_cost_cents": max_cost,
        "priority": priority,
        "allowed_regions": list(allowed) if allowed is not None else ["r1"],
    }


def max_overlap(intervals):
    events = {}
    for start, end in intervals:
        events[start] = events.get(start, 0) + 1
        events[end] = events.get(end, 0) - 1
    current = 0
    peak = 0
    for t in sorted(events):
        current += events[t]
        if current > peak:
            peak = current
    return peak


def validate_plan(plan, nodes, storages, jobs):
    require(isinstance(plan, dict), "plan result must be a dict")
    require("assignments" in plan, "missing assignments")
    require("unassigned" in plan, "missing unassigned")
    require("summary" in plan, "missing summary")
    require(isinstance(plan["assignments"], list), "assignments must be a list")
    require(isinstance(plan["unassigned"], list), "unassigned must be a list")
    require(isinstance(plan["summary"], dict), "summary must be a dict")

    assignments = plan["assignments"]
    unassigned = plan["unassigned"]
    summary = plan["summary"]

    node_map = {n["id"]: n for n in nodes}
    storage_map = {s["id"]: s for s in storages}
    job_map = {j["id"]: j for j in jobs}
    input_index = {j["id"]: i for i, j in enumerate(jobs)}

    require("total_cost_cents" in summary, "summary missing total_cost_cents")
    require("peak_concurrency_by_node" in summary, "summary missing peak_concurrency_by_node")
    require(is_int(summary["total_cost_cents"]), "summary total_cost_cents must be int")
    require(
        isinstance(summary["peak_concurrency_by_node"], dict),
        "summary peak_concurrency_by_node must be dict",
    )

    assigned_ids = []
    unassigned_ids = []
    node_intervals = {}
    reserved_by_storage = {}
    total_cost = 0

    required_assignment_fields = {
        "job_id",
        "node_id",
        "storage_id",
        "region",
        "runtime_minutes",
        "start_minute",
        "end_minute",
        "cost_breakdown",
        "total_cost_cents",
    }

    for a in assignments:
        require(isinstance(a, dict), "assignment must be dict")
        require(
            required_assignment_fields.issubset(a.keys()),
            "assignment missing required fields",
        )
        jid = a["job_id"]
        assigned_ids.append(jid)
        require(jid in job_map, f"unknown assigned job_id {jid!r}")
        job = job_map[jid]

        nid = a["node_id"]
        sid = a["storage_id"]
        require(nid in node_map, f"unknown node_id {nid!r}")
        require(sid in storage_map, f"unknown storage_id {sid!r}")
        node = node_map[nid]
        storage = storage_map[sid]

        require(node.get("online") is True, f"assigned offline node {nid}")
        require(storage.get("online") is True, f"assigned offline storage {sid}")
        require(job["codec"] in node["supported_codecs"], f"codec mismatch for {jid}")

        node_res = node["max_resolution"]
        job_res = job["resolution"]
        require(node_res in RES_RANK, f"invalid node resolution {node_res!r}")
        require(job_res in RES_RANK, f"invalid job resolution {job_res!r}")
        require(RES_RANK[node_res] >= RES_RANK[job_res], f"resolution too low for {jid}")

        if job["gpu_required"]:
            require(node["gpu_count"] >= 1, f"GPU requirement not met for {jid}")
        require(node["cpu_cores"] >= job["cpu_cores"], f"CPU requirement not met for {jid}")
        require(
            node["bandwidth_mbps"] >= job["min_bandwidth_mbps"],
            f"bandwidth requirement not met for {jid}",
        )

        allowed = job["allowed_regions"]
        require(node["region"] in allowed, f"node region not allowed for {jid}")
        require(storage["region"] == node["region"], f"storage/node region mismatch for {jid}")
        require(storage["region"] in allowed, f"storage region not allowed for {jid}")
        require(a["region"] == node["region"], f"assignment region mismatch for {jid}")

        runtime = max(1, math.ceil(job["estimated_minutes"] / node["speed_factor"]))
        require(is_int(a["runtime_minutes"]), f"runtime must be int for {jid}")
        require(a["runtime_minutes"] == runtime, f"wrong runtime for {jid}")
        require(is_int(a["start_minute"]), f"start must be int for {jid}")
        require(is_int(a["end_minute"]), f"end must be int for {jid}")
        require(a["start_minute"] >= job["arrival_minute"], f"start before arrival for {jid}")
        require(a["end_minute"] == a["start_minute"] + runtime, f"end/runtime mismatch for {jid}")
        require(a["end_minute"] <= job["deadline_minute"], f"end after deadline for {jid}")

        expected_transcode = runtime * node["price_cents_per_min"]
        expected_storage = job["output_size_gb"] * storage["price_cents_per_gb"]
        expected_total = expected_transcode + expected_storage

        require(isinstance(a["cost_breakdown"], dict), f"cost_breakdown not dict for {jid}")
        require(
            "transcode_cents" in a["cost_breakdown"]
            and "storage_cents" in a["cost_breakdown"],
            f"cost_breakdown missing fields for {jid}",
        )
        require(
            is_int(a["cost_breakdown"]["transcode_cents"])
            and is_int(a["cost_breakdown"]["storage_cents"]),
            f"cost breakdown values must be int for {jid}",
        )
        require(
            a["cost_breakdown"]["transcode_cents"] == expected_transcode,
            f"wrong transcode_cents for {jid}",
        )
        require(
            a["cost_breakdown"]["storage_cents"] == expected_storage,
            f"wrong storage_cents for {jid}",
        )
        require(is_int(a["total_cost_cents"]), f"total_cost_cents must be int for {jid}")
        require(a["total_cost_cents"] == expected_total, f"wrong total_cost_cents for {jid}")
        require(
            a["total_cost_cents"] == expected_transcode + expected_storage,
            f"cost breakdown sum mismatch for {jid}",
        )
        require(
            a["total_cost_cents"] <= job["max_cost_cents"],
            f"assigned job exceeds max_cost_cents: {jid}",
        )

        node_intervals.setdefault(nid, []).append((a["start_minute"], a["end_minute"]))
        reserved_by_storage[sid] = reserved_by_storage.get(sid, 0) + job["output_size_gb"]
        require(
            storage["used_gb"] + reserved_by_storage[sid] <= storage["capacity_gb"],
            f"storage capacity exceeded for {sid}",
        )
        total_cost += a["total_cost_cents"]

    for u in unassigned:
        require(isinstance(u, dict), "unassigned entry must be dict")
        require("job_id" in u and "reason" in u, "unassigned entry missing fields")
        jid = u["job_id"]
        unassigned_ids.append(jid)
        require(jid in job_map, f"unknown unassigned job_id {jid!r}")
        require(u["reason"] in VALID_REASONS, f"invalid unassigned reason {u['reason']!r}")

    all_output_ids = assigned_ids + unassigned_ids
    require(len(all_output_ids) == len(set(all_output_ids)), "duplicate job in output")
    require(
        set(all_output_ids) == set(job_map.keys()),
        "output jobs do not exactly cover input jobs",
    )

    expected_order = [
        j["id"]
        for j in sorted(
            jobs,
            key=lambda j: (j["priority"], j["arrival_minute"], input_index[j["id"]]),
        )
    ]
    assigned_set = set(assigned_ids)
    unassigned_set = set(unassigned_ids)
    require(
        assigned_ids == [jid for jid in expected_order if jid in assigned_set],
        "assignments are not in processing order",
    )
    require(
        unassigned_ids == [jid for jid in expected_order if jid in unassigned_set],
        "unassigned entries are not in processing order",
    )

    peaks = {}
    for nid, intervals in node_intervals.items():
        peak = max_overlap(intervals)
        peaks[nid] = peak
        require(
            peak <= node_map[nid]["max_concurrent_jobs"],
            f"node concurrency limit exceeded on {nid}",
        )

    summary_peaks = summary["peak_concurrency_by_node"]
    for nid, peak in peaks.items():
        require(nid in summary_peaks, f"summary missing peak for node {nid}")
        require(is_int(summary_peaks[nid]), f"peak for node {nid} must be int")
        require(summary_peaks[nid] == peak, f"wrong peak for node {nid}")

    for nid, val in summary_peaks.items():
        require(nid in node_map, f"summary contains unknown node {nid}")
        require(is_int(val), f"peak for node {nid} must be int")
        require(val == peaks.get(nid, 0), f"wrong summary peak for node {nid}")

    require(summary["total_cost_cents"] == total_cost, "summary total_cost_cents mismatch")


def write_case(root, name, nodes, storages, jobs):
    case_dir = Path(root) / name
    case_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "nodes": case_dir / "nodes.json",
        "storages": case_dir / "storages.json",
        "jobs": case_dir / "jobs.json",
    }
    paths["nodes"].write_text(json.dumps(nodes, ensure_ascii=False), encoding="utf-8")
    paths["storages"].write_text(json.dumps(storages, ensure_ascii=False), encoding="utf-8")
    paths["jobs"].write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
    return paths


def main():
    checks = []
    failures = []

    def run_check(name, fn):
        try:
            fn()
            checks.append({"name": name, "pass": True})
        except Exception as exc:
            checks.append({"name": name, "pass": False})
            failures.append(f"{name}: {type(exc).__name__}: {exc}")

    def finish(exit_after=True):
        result = {
            "pass": len(failures) == 0,
            "checks": checks,
            "failures": failures,
        }
        print(json.dumps(result, ensure_ascii=False))
        if exit_after:
            sys.exit(0 if result["pass"] else 1)

    if len(sys.argv) != 2:
        failures.append("usage: python3 check.py <workspace_dir>")
        checks.append({"name": "arguments", "pass": False})
        finish()

    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        failures.append(f"workspace_dir not found: {workspace}")
        checks.append({"name": "workspace", "pass": False})
        finish()

    data_dir = workspace / "data"
    data_dir.mkdir(exist_ok=True)
    sample_data = {
        "nodes.json": [make_node("n1")],
        "storages.json": [make_storage("s1")],
        "jobs.json": [make_job("j1")],
    }
    for filename, payload in sample_data.items():
        path = data_dir / filename
        if not path.is_file():
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    import_error = None
    plan_fn = None
    try:
        sys.path.insert(0, str(workspace))
        import transcode_dispatch as td  # type: ignore

        plan_fn = getattr(td, "plan_transcode", None)
    except Exception as exc:
        import_error = f"{type(exc).__name__}: {exc}"

    def api_plan(nodes, storages, jobs):
        require(import_error is None, f"package import failed: {import_error}")
        require(callable(plan_fn), "transcode_dispatch.plan_transcode is missing or not callable")
        return plan_fn(copy.deepcopy(nodes), copy.deepcopy(storages), copy.deepcopy(jobs))

    def run_cli(args):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(workspace)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-m", "transcode_dispatch.cli", *args],
            cwd=str(workspace),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )

    try:
        with tempfile.TemporaryDirectory(prefix="transcode_dispatch_check_") as tmp:
            tmp_root = Path(tmp)

            def check_package_export():
                require(import_error is None, f"package import failed: {import_error}")
                require(callable(plan_fn), "plan_transcode export missing")

            run_check("package_export", check_package_export)

            def check_provided_cli():
                provided_nodes_path = workspace / "data" / "nodes.json"
                provided_storages_path = workspace / "data" / "storages.json"
                provided_jobs_path = workspace / "data" / "jobs.json"
                require(provided_nodes_path.is_file(), "data/nodes.json missing")
                require(provided_storages_path.is_file(), "data/storages.json missing")
                require(provided_jobs_path.is_file(), "data/jobs.json missing")

                before = {
                    p: p.read_bytes()
                    for p in (
                        provided_nodes_path,
                        provided_storages_path,
                        provided_jobs_path,
                    )
                }
                out_path = tmp_root / "provided_plan.json"
                proc = run_cli(
                    [
                        "plan",
                        "--nodes",
                        "data/nodes.json",
                        "--storages",
                        "data/storages.json",
                        "--jobs",
                        "data/jobs.json",
                        "--out",
                        str(out_path),
                    ]
                )
                require(
                    proc.returncode == 0,
                    f"provided CLI exited {proc.returncode}; stderr={proc.stderr[:500]}",
                )
                require(out_path.is_file(), "CLI --out did not create output file")
                plan = json.loads(out_path.read_text(encoding="utf-8"))
                nodes = json.loads(provided_nodes_path.read_text(encoding="utf-8"))
                storages = json.loads(provided_storages_path.read_text(encoding="utf-8"))
                jobs = json.loads(provided_jobs_path.read_text(encoding="utf-8"))
                validate_plan(plan, nodes, storages, jobs)

                after = {p: p.read_bytes() for p in before}
                require(before == after, "CLI modified provided input files")

            run_check("provided_cli_plan_and_structure", check_provided_cli)

            def check_cli_stdout_and_determinism():
                nodes = [
                    make_node("n1", concurrency=3, price=10),
                ]
                storages = [
                    make_storage("s1", capacity=50, price=2),
                ]
                jobs = [
                    make_job("j1", estimated=3, priority=1),
                    make_job(
                        "j2",
                        codec="vp9",
                        estimated=1,
                        priority=2,
                        allowed=["r1"],
                    ),
                    make_job("j3", estimated=2, priority=3),
                ]
                paths = write_case(tmp_root, "cli_det", nodes, storages, jobs)
                before = {k: p.read_bytes() for k, p in paths.items()}

                out1 = tmp_root / "det_out1.json"
                out2 = tmp_root / "det_out2.json"
                base_args = [
                    "plan",
                    "--nodes",
                    str(paths["nodes"]),
                    "--storages",
                    str(paths["storages"]),
                    "--jobs",
                    str(paths["jobs"]),
                ]
                p1 = run_cli([*base_args, "--out", str(out1)])
                p2 = run_cli([*base_args, "--out", str(out2)])
                require(p1.returncode == 0, f"first CLI run failed: {p1.stderr[:300]}")
                require(p2.returncode == 0, f"second CLI run failed: {p2.stderr[:300]}")
                require(out1.is_file() and out2.is_file(), "CLI output files missing")
                b1 = out1.read_bytes()
                b2 = out2.read_bytes()
                require(b1 == b2, "repeated CLI runs are not byte-identical")
                plan1 = json.loads(b1.decode("utf-8"))
                plan2 = json.loads(b2.decode("utf-8"))
                require(plan1 == plan2, "repeated CLI plans differ")
                validate_plan(plan1, nodes, storages, jobs)

                p3 = run_cli(base_args)
                require(p3.returncode == 0, f"CLI without --out failed: {p3.stderr[:300]}")
                stdout_plan = json.loads(p3.stdout)
                require(stdout_plan == plan1, "CLI stdout plan differs from --out plan")

                after = {k: p.read_bytes() for k, p in paths.items()}
                require(before == after, "CLI modified fixture input files")

            run_check("cli_stdout_and_deterministic_output", check_cli_stdout_and_determinism)

            def check_hardware_and_region():
                nodes = [
                    make_node(
                        "n720",
                        region="r1",
                        codecs=["h264"],
                        resolution="720p",
                        gpu=0,
                        cpu=4,
                        bandwidth=50,
                        concurrency=2,
                        price=10,
                    ),
                    make_node(
                        "n1080",
                        region="r1",
                        codecs=["h264", "hevc"],
                        resolution="1080p",
                        gpu=1,
                        cpu=8,
                        bandwidth=100,
                        concurrency=2,
                        price=10,
                    ),
                    make_node(
                        "n4k",
                        region="r2",
                        codecs=["h264", "hevc", "av1"],
                        resolution="4k",
                        gpu=1,
                        cpu=16,
                        bandwidth=200,
                        concurrency=2,
                        price=20,
                    ),
                    make_node(
                        "n_offline",
                        region="r1",
                        codecs=["h264", "hevc", "av1"],
                        resolution="4k",
                        gpu=1,
                        cpu=32,
                        bandwidth=500,
                        concurrency=10,
                        price=1,
                        online=False,
                    ),
                ]
                storages = [
                    make_storage("s_r1", region="r1", capacity=100, price=1),
                    make_storage(
                        "s_r1_offline",
                        region="r1",
                        capacity=100,
                        price=0,
                        online=False,
                    ),
                    make_storage("s_r2", region="r2", capacity=100, price=5),
                ]
                jobs = [
                    make_job(
                        "j_1080",
                        codec="h264",
                        resolution="1080p",
                        gpu=False,
                        cpu=4,
                        bandwidth=50,
                        estimated=10,
                        priority=1,
                        allowed=["r1"],
                    ),
                    make_job(
                        "j_4k",
                        codec="hevc",
                        resolution="4k",
                        gpu=True,
                        cpu=8,
                        bandwidth=100,
                        estimated=10,
                        priority=1,
                        allowed=["r1", "r2"],
                    ),
                    make_job(
                        "j_gpu720",
                        codec="h264",
                        resolution="720p",
                        gpu=True,
                        cpu=4,
                        bandwidth=50,
                        estimated=5,
                        priority=2,
                        allowed=["r1"],
                    ),
                    make_job(
                        "j_nostor",
                        codec="h264",
                        resolution="720p",
                        gpu=False,
                        cpu=4,
                        bandwidth=50,
                        estimated=1,
                        priority=2,
                        allowed=["r9"],
                    ),
                    make_job(
                        "j_vp9",
                        codec="vp9",
                        resolution="720p",
                        estimated=1,
                        priority=3,
                        allowed=["r1"],
                    ),
                    make_job(
                        "j_highcpu",
                        codec="h264",
                        resolution="720p",
                        cpu=99,
                        estimated=1,
                        priority=3,
                        allowed=["r1"],
                    ),
                    make_job(
                        "j_highbw",
                        codec="h264",
                        resolution="720p",
                        bandwidth=999,
                        estimated=1,
                        priority=3,
                        allowed=["r1"],
                    ),
                ]

                plan = api_plan(nodes, storages, jobs)
                validate_plan(plan, nodes, storages, jobs)
                assigned = {a["job_id"]: a for a in plan["assignments"]}
                reasons = {u["job_id"]: u["reason"] for u in plan["unassigned"]}

                require("j_1080" in assigned, "j_1080 should be assigned")
                require(assigned["j_1080"]["node_id"] == "n1080", "wrong node for j_1080")
                require(assigned["j_1080"]["storage_id"] == "s_r1", "wrong storage for j_1080")

                require("j_4k" in assigned, "j_4k should be assigned")
                require(assigned["j_4k"]["node_id"] == "n4k", "wrong node for j_4k")
                require(
                    assigned["j_4k"]["storage_id"] == "s_r2",
                    "j_4k must use storage in node region",
                )

                require("j_gpu720" in assigned, "j_gpu720 should be assigned")
                require(
                    assigned["j_gpu720"]["node_id"] == "n1080",
                    "GPU job must not select gpu_count=0 node",
                )
                require(
                    reasons.get("j_nostor") == "no_matching_storage",
                    "allowed-region/cross-region storage failure reason wrong",
                )
                for jid in ("j_vp9", "j_highcpu", "j_highbw"):
                    require(
                        reasons.get(jid) == "no_matching_node",
                        f"{jid} should be no_matching_node",
                    )

                # Only 1080p-capable node for a 4k job -> no_matching_node.
                n_mini = [make_node("only1080", resolution="1080p", cpu=8, bandwidth=200)]
                s_mini = [make_storage("smini", capacity=100)]
                j_res = [
                    make_job(
                        "j_res",
                        resolution="4k",
                        cpu=4,
                        bandwidth=50,
                        allowed=["r1"],
                    )
                ]
                p_res = api_plan(n_mini, s_mini, j_res)
                validate_plan(p_res, n_mini, s_mini, j_res)
                require(
                    p_res["unassigned"][0]["reason"] == "no_matching_node",
                    "1080p node accepted a 4k job",
                )

                # No GPU anywhere -> no_matching_node.
                n_gpu = [make_node("nogpu", resolution="4k", gpu=0)]
                j_gpu = [make_job("j_gpu", resolution="720p", gpu=True)]
                p_gpu = api_plan(n_gpu, s_mini, j_gpu)
                validate_plan(p_gpu, n_gpu, s_mini, j_gpu)
                require(
                    p_gpu["unassigned"][0]["reason"] == "no_matching_node",
                    "GPU-required job matched gpu_count=0 node",
                )

                # Offline node cannot match -> no_matching_node.
                n_off = [make_node("off", online=False)]
                j_off = [make_job("j_off")]
                p_off = api_plan(n_off, s_mini, j_off)
                validate_plan(p_off, n_off, s_mini, j_off)
                require(
                    p_off["unassigned"][0]["reason"] == "no_matching_node",
                    "offline node was considered matching",
                )

                # Matching node but only offline same-region storage -> no_matching_storage.
                n_ok = [make_node("nok")]
                s_offline = [make_storage("soff", online=False)]
                j_st = [make_job("j_st")]
                p_st = api_plan(n_ok, s_offline, j_st)
                validate_plan(p_st, n_ok, s_offline, j_st)
                require(
                    p_st["unassigned"][0]["reason"] == "no_matching_storage",
                    "offline storage should produce no_matching_storage",
                )

            run_check("hardware_and_region_matching", check_hardware_and_region)

            def check_timing_and_concurrency():
                # Runtime ceil and max(1, ...).
                nodes_rt = [
                    make_node("nrt", speed=2.5, concurrency=5),
                ]
                storages_rt = [make_storage("srt", capacity=100)]
                jobs_rt = [
                    make_job("j_ceil", estimated=11, priority=1, deadline=20),
                    make_job("j_min", estimated=0, priority=2, deadline=20),
                ]
                p_rt = api_plan(nodes_rt, storages_rt, jobs_rt)
                validate_plan(p_rt, nodes_rt, storages_rt, jobs_rt)
                by_id = {a["job_id"]: a for a in p_rt["assignments"]}
                require(by_id["j_ceil"]["runtime_minutes"] == 5, "ceil runtime calculation wrong")
                require(by_id["j_min"]["runtime_minutes"] == 1, "runtime max(1,...) wrong")

                # max_concurrent_jobs = 1: no overlap, waiting, deadline exact and sla failure.
                nodes_c1 = [
                    make_node("nc1", concurrency=1, speed=1, price=10),
                ]
                storages_c1 = [make_storage("sc1", capacity=100)]
                jobs_c1 = [
                    make_job("j1", estimated=10, priority=1, deadline=30),
                    make_job("j2", estimated=10, priority=2, deadline=30),
                    make_job("j3", estimated=10, arrival=5, priority=3, deadline=12),
                    make_job("j4", estimated=5, priority=4, deadline=25),
                ]
                p_c1 = api_plan(nodes_c1, storages_c1, jobs_c1)
                validate_plan(p_c1, nodes_c1, storages_c1, jobs_c1)
                amap = {a["job_id"]: a for a in p_c1["assignments"]}
                require(amap["j1"]["start_minute"] == 0, "j1 start wrong")
                require(amap["j2"]["start_minute"] == 10, "j2 should wait for j1")
                require("j3" not in amap, "j3 should be SLA infeasible")
                require(
                    {u["job_id"]: u["reason"] for u in p_c1["unassigned"]}.get("j3")
                    == "sla_infeasible",
                    "j3 reason wrong",
                )
                require(amap["j4"]["start_minute"] == 20, "j4 should wait for both intervals")
                require(
                    amap["j4"]["end_minute"] == 25,
                    "deadline equality end_minute<=deadline_minute must be allowed",
                )
                require(
                    p_c1["summary"]["peak_concurrency_by_node"].get("nc1") == 1,
                    "peak concurrency for cap=1 wrong",
                )

                # max_concurrent_jobs = 2: two overlap allowed, third cannot overlap.
                nodes_c2 = [
                    make_node("nc2", concurrency=2, speed=1),
                ]
                storages_c2 = [make_storage("sc2", capacity=100)]
                jobs_c2 = [
                    make_job("ja", estimated=10, priority=1, deadline=40),
                    make_job("jb", estimated=10, priority=2, deadline=40),
                    make_job("jc", estimated=10, priority=3, deadline=40),
                ]
                p_c2 = api_plan(nodes_c2, storages_c2, jobs_c2)
                validate_plan(p_c2, nodes_c2, storages_c2, jobs_c2)
                starts_c2 = {a["job_id"]: a["start_minute"] for a in p_c2["assignments"]}
                require(starts_c2["ja"] == 0 and starts_c2["jb"] == 0, "two jobs may overlap")
                require(starts_c2["jc"] == 10, "third overlapping job should be shifted")
                require(
                    p_c2["summary"]["peak_concurrency_by_node"].get("nc2") == 2,
                    "peak concurrency for cap=2 wrong",
                )

                # Earliest feasible start can occur at an interval end before another interval ends.
                jobs_hole = [
                    make_job("ha", estimated=10, priority=1, deadline=30),
                    make_job("hb", estimated=5, priority=2, deadline=30),
                    make_job("hc", estimated=10, priority=3, deadline=30),
                ]
                p_hole = api_plan(nodes_c2, storages_c2, jobs_hole)
                validate_plan(p_hole, nodes_c2, storages_c2, jobs_hole)
                starts_hole = {a["job_id"]: a["start_minute"] for a in p_hole["assignments"]}
                require(starts_hole["ha"] == 0, "hole test ha start wrong")
                require(starts_hole["hb"] == 0, "hole test hb start wrong")
                require(
                    starts_hole["hc"] == 5,
                    f"earliest feasible start should be 5, got {starts_hole['hc']}",
                )
                require(
                    p_hole["summary"]["peak_concurrency_by_node"].get("nc2") == 2,
                    "hole test peak concurrency wrong",
                )

            run_check("runtime_timing_and_concurrency", check_timing_and_concurrency)

            def check_priority_input_order():
                nodes = [make_node("norder", concurrency=10, speed=1)]
                storages = [make_storage("sorder", capacity=100)]
                jobs = [
                    make_job("j_mid", priority=2, arrival=0, estimated=1),
                    make_job("j_late", priority=1, arrival=5, estimated=1),
                    make_job("j_early", priority=1, arrival=2, estimated=1),
                    make_job("j_tie", priority=1, arrival=2, estimated=1),
                    make_job(
                        "j_bad1",
                        priority=1,
                        arrival=3,
                        codec="bad1",
                        estimated=1,
                    ),
                    make_job(
                        "j_bad2",
                        priority=1,
                        arrival=3,
                        codec="bad2",
                        estimated=1,
                    ),
                ]
                plan = api_plan(nodes, storages, jobs)
                validate_plan(plan, nodes, storages, jobs)
                require(
                    [a["job_id"] for a in plan["assignments"]]
                    == ["j_early", "j_tie", "j_late", "j_mid"],
                    "assignments not ordered by (priority, arrival, input index)",
                )
                require(
                    [u["job_id"] for u in plan["unassigned"]] == ["j_bad1", "j_bad2"],
                    "unassigned entries not in processing order",
                )

            run_check("priority_and_input_order", check_priority_input_order)

            def check_capacity_accumulation():
                nodes = [make_node("ncap", concurrency=10, speed=1)]
                storages = [
                    make_storage("s1", capacity=10, used=0, price=1),
                    make_storage("s2", capacity=10, used=0, price=10),
                ]
                jobs = [
                    make_job("c1", output_size=6, estimated=1, priority=1, max_cost=100000),
                    make_job("c2", output_size=5, estimated=1, priority=2, max_cost=100000),
                    make_job("c3", output_size=5, estimated=1, priority=3, max_cost=100000),
                    make_job("c4", output_size=5, estimated=1, priority=4, max_cost=100000),
                ]
                plan = api_plan(nodes, storages, jobs)
                validate_plan(plan, nodes, storages, jobs)
                amap = {a["job_id"]: a for a in plan["assignments"]}
                reasons = {u["job_id"]: u["reason"] for u in plan["unassigned"]}

                require(amap["c1"]["storage_id"] == "s1", "c1 should use cheaper s1")
                require(
                    amap["c2"]["storage_id"] == "s2",
                    "c2 should switch storage after cumulative capacity exhaustion on s1",
                )
                require(
                    amap["c3"]["storage_id"] == "s2",
                    "c3 should fit exact remaining capacity on s2",
                )
                require(
                    reasons.get("c4") == "storage_capacity_exhausted",
                    "c4 should fail with storage_capacity_exhausted",
                )

            run_check("cumulative_storage_capacity", check_capacity_accumulation)

            def check_cost_optimization_and_ties():
                # Total cost, not just transcode cost, chooses node/storage pair.
                nodes = [
                    make_node("n1", region="r1", concurrency=5, speed=1, price=10),
                    make_node("n2", region="r2", concurrency=5, speed=1, price=20),
                ]
                storages = [
                    make_storage("s1", region="r1", capacity=100, price=100),
                    make_storage("s2", region="r2", capacity=100, price=10),
                ]
                jobs = [
                    make_job(
                        "j_boundary",
                        estimated=2,
                        output_size=1,
                        priority=1,
                        max_cost=50,
                        allowed=["r1", "r2"],
                    ),
                    make_job(
                        "j_over",
                        estimated=2,
                        output_size=1,
                        priority=2,
                        max_cost=49,
                        allowed=["r1", "r2"],
                    ),
                ]
                plan = api_plan(nodes, storages, jobs)
                validate_plan(plan, nodes, storages, jobs)
                amap = {a["job_id"]: a for a in plan["assignments"]}
                reasons = {u["job_id"]: u["reason"] for u in plan["unassigned"]}
                require(
                    amap["j_boundary"]["node_id"] == "n2"
                    and amap["j_boundary"]["storage_id"] == "s2",
                    "cost optimizer did not choose lower total-cost pair n2/s2",
                )
                require(
                    amap["j_boundary"]["total_cost_cents"] == 50,
                    "max_cost equality should be accepted",
                )
                require(
                    reasons.get("j_over") == "cost_exceeded",
                    "job over max_cost should be cost_exceeded",
                )

                # Equal total, start, then node id / storage id lexicographic.
                nodes_tie = [
                    make_node("nA", region="r1", concurrency=5, speed=1, price=10),
                    make_node("nZ", region="r1", concurrency=5, speed=1, price=10),
                ]
                storages_tie = [
                    make_storage("sA", region="r1", capacity=100, price=1),
                    make_storage("sZ", region="r1", capacity=100, price=1),
                ]
                jobs_tie = [
                    make_job("j_tie", estimated=2, output_size=1, max_cost=1000),
                ]
                p_tie = api_plan(nodes_tie, storages_tie, jobs_tie)
                validate_plan(p_tie, nodes_tie, storages_tie, jobs_tie)
                a_tie = p_tie["assignments"][0]
                require(
                    a_tie["node_id"] == "nA" and a_tie["storage_id"] == "sA",
                    "equal-cost tie did not use (start,node.id,storage.id) order",
                )

                # Equal cost but different start_minute: start_minute precedes node id.
                nodes_start = [
                    make_node("a_node", region="r1", concurrency=1, speed=1, price=10),
                    make_node("z_node", region="r1", concurrency=1, speed=1, price=10),
                ]
                storages_start = [
                    make_storage("s_start", region="r1", capacity=100, price=1),
                ]
                jobs_start = [
                    make_job("blocker", estimated=10, priority=1, max_cost=10000),
                    make_job("target", estimated=10, priority=2, max_cost=10000),
                ]
                p_start = api_plan(nodes_start, storages_start, jobs_start)
                validate_plan(p_start, nodes_start, storages_start, jobs_start)
                start_map = {a["job_id"]: a for a in p_start["assignments"]}
                require(
                    start_map["blocker"]["node_id"] == "a_node",
                    "blocker should choose lexicographically smaller a_node",
                )
                require(
                    start_map["target"]["node_id"] == "z_node"
                    and start_map["target"]["start_minute"] == 0,
                    "equal cost must prefer earlier start_minute over lexicographic node id",
                )

            run_check("cost_optimum_ties_and_boundary", check_cost_optimization_and_ties)

            def check_reason_priority():
                base_node = make_node("nr", concurrency=1, speed=1, price=10)
                base_storage = make_storage("sr", capacity=10, used=0, price=1)
                base_job = make_job("jr", estimated=1, output_size=1, max_cost=1000)

                # no_matching_node beats no storage.
                n1 = [copy.deepcopy(base_node)]
                s1 = [copy.deepcopy(base_storage)]
                j1 = copy.deepcopy(base_job)
                j1["codec"] = "unsupported"
                j1["allowed_regions"] = ["r9"]
                p1 = api_plan(n1, s1, [j1])
                validate_plan(p1, n1, s1, [j1])
                require(
                    p1["unassigned"][0]["reason"] == "no_matching_node",
                    "no_matching_node priority wrong",
                )

                # no_matching_storage beats sla_infeasible.
                n2 = [copy.deepcopy(base_node)]
                s2 = [copy.deepcopy(base_storage)]
                s2[0]["online"] = False
                j2 = copy.deepcopy(base_job)
                j2["deadline_minute"] = 0
                p2 = api_plan(n2, s2, [j2])
                validate_plan(p2, n2, s2, [j2])
                require(
                    p2["unassigned"][0]["reason"] == "no_matching_storage",
                    "no_matching_storage priority wrong",
                )

                # sla_infeasible beats storage capacity and cost.
                n3 = [copy.deepcopy(base_node)]
                s3 = [make_storage("sr", capacity=1, used=1, price=1)]
                j3 = copy.deepcopy(base_job)
                j3["output_size_gb"] = 2
                j3["deadline_minute"] = 0
                j3["max_cost_cents"] = 1
                p3 = api_plan(n3, s3, [j3])
                validate_plan(p3, n3, s3, [j3])
                require(
                    p3["unassigned"][0]["reason"] == "sla_infeasible",
                    "sla_infeasible priority wrong",
                )

                # storage_capacity_exhausted beats cost_exceeded.
                n4 = [copy.deepcopy(base_node)]
                s4 = [make_storage("sr", capacity=1, used=1, price=1)]
                j4 = copy.deepcopy(base_job)
                j4["output_size_gb"] = 2
                j4["max_cost_cents"] = 1
                p4 = api_plan(n4, s4, [j4])
                validate_plan(p4, n4, s4, [j4])
                require(
                    p4["unassigned"][0]["reason"] == "storage_capacity_exhausted",
                    "storage capacity priority wrong",
                )

                # Cost exceeded only.
                n5 = [copy.deepcopy(base_node)]
                s5 = [copy.deepcopy(base_storage)]
                j5 = copy.deepcopy(base_job)
                j5["max_cost_cents"] = 1
                p5 = api_plan(n5, s5, [j5])
                validate_plan(p5, n5, s5, [j5])
                require(
                    p5["unassigned"][0]["reason"] == "cost_exceeded",
                    "cost_exceeded reason wrong",
                )

            run_check("unassigned_reason_priority", check_reason_priority)

            def check_input_immutability_and_determinism():
                nodes = [
                    make_node("nd1", region="r1", concurrency=2, speed=1, price=10),
                    make_node("nd2", region="r2", concurrency=1, speed=2, price=20),
                ]
                storages = [
                    make_storage("sd1", region="r1", capacity=10, price=2),
                    make_storage("sd2", region="r2", capacity=20, price=5),
                ]
                jobs = [
                    make_job(
                        "jd1",
                        estimated=3,
                        priority=1,
                        allowed=["r1", "r2"],
                        max_cost=10000,
                    ),
                    make_job(
                        "jd2",
                        codec="vp9",
                        priority=2,
                        allowed=["r1"],
                    ),
                    make_job(
                        "jd3",
                        estimated=4,
                        arrival=1,
                        priority=3,
                        allowed=["r1", "r2"],
                        max_cost=10000,
                    ),
                ]
                original_nodes = copy.deepcopy(nodes)
                original_storages = copy.deepcopy(storages)
                original_jobs = copy.deepcopy(jobs)

                require(callable(plan_fn), "plan_transcode unavailable")
                result1 = plan_fn(nodes, storages, jobs)
                require(nodes == original_nodes, "plan_transcode mutated nodes")
                require(storages == original_storages, "plan_transcode mutated storages")
                require(jobs == original_jobs, "plan_transcode mutated jobs")

                result2 = plan_fn(nodes, storages, jobs)
                require(result1 == result2, "two API calls on same input differ")
                validate_plan(result1, original_nodes, original_storages, original_jobs)
                try:
                    json.dumps(result1)
                except Exception as exc:
                    raise AssertionError(f"plan result is not JSON serializable: {exc}")

            run_check("api_immutability_and_determinism", check_input_immutability_and_determinism)

            def check_invalid_configuration_api():
                require(callable(plan_fn), "plan_transcode unavailable")

                def expect_value_error(nodes, storages, jobs, label):
                    try:
                        plan_fn(
                            copy.deepcopy(nodes),
                            copy.deepcopy(storages),
                            copy.deepcopy(jobs),
                        )
                    except ValueError:
                        return
                    except Exception as exc:
                        raise AssertionError(
                            f"{label}: expected ValueError, got {type(exc).__name__}: {exc}"
                        )
                    raise AssertionError(f"{label}: expected ValueError, but call succeeded")

                base_nodes = [make_node("nv")]
                base_storages = [make_storage("sv")]
                base_jobs = [make_job("jv")]

                bad_node_res = copy.deepcopy(base_nodes)
                bad_node_res[0]["max_resolution"] = "1440p"
                expect_value_error(bad_node_res, base_storages, base_jobs, "invalid node resolution")

                bad_job_res = copy.deepcopy(base_jobs)
                bad_job_res[0]["resolution"] = "1440p"
                expect_value_error(base_nodes, base_storages, bad_job_res, "invalid job resolution")

                bad_speed = copy.deepcopy(base_nodes)
                bad_speed[0]["speed_factor"] = 0.05
                expect_value_error(bad_speed, base_storages, base_jobs, "speed_factor < 0.1")

                # speed_factor == 0.1 is valid and boundary runtime must work.
                n_boundary = [make_node("n01", speed=0.1, concurrency=2)]
                s_boundary = [make_storage("s01")]
                j_boundary = [make_job("j01", estimated=1, deadline=20)]
                p_boundary = api_plan(n_boundary, s_boundary, j_boundary)
                validate_plan(p_boundary, n_boundary, s_boundary, j_boundary)
                require(
                    p_boundary["assignments"][0]["runtime_minutes"] == 10,
                    "speed_factor=0.1 boundary runtime wrong",
                )

            run_check("invalid_configuration_api", check_invalid_configuration_api)

            def check_invalid_cli_and_no_output():
                nodes = [
                    make_node(
                        "badn",
                        resolution="1440p",
                    )
                ]
                storages = [make_storage("sbad")]
                jobs = [make_job("jbad")]
                paths = write_case(tmp_root, "cli_invalid", nodes, storages, jobs)
                before = {k: p.read_bytes() for k, p in paths.items()}

                out_path = tmp_root / "invalid_should_not_exist.json"
                proc = run_cli(
                    [
                        "plan",
                        "--nodes",
                        str(paths["nodes"]),
                        "--storages",
                        str(paths["storages"]),
                        "--jobs",
                        str(paths["jobs"]),
                        "--out",
                        str(out_path),
                    ]
                )
                require(
                    proc.returncode == 2,
                    f"invalid CLI config should exit 2, got {proc.returncode}",
                )
                require(
                    not out_path.exists(),
                    "failed CLI invocation must not create output file",
                )
                after = {k: p.read_bytes() for k, p in paths.items()}
                require(before == after, "failed CLI invocation modified input files")

            run_check("invalid_cli_exit_code_and_no_output", check_invalid_cli_and_no_output)

    except Exception as exc:
        checks.append({"name": "checker_internal", "pass": False})
        failures.append(f"checker_internal: {type(exc).__name__}: {exc}")

    finish()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        print(
            json.dumps(
                {
                    "pass": False,
                    "checks": [{"name": "script", "pass": False}],
                    "failures": [f"script: {type(exc).__name__}: {exc}"],
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)
