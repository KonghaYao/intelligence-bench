import copy
import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path


CHECKS = []
FAILURES = []
PY = sys.executable


def record(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:
        msg = f"{name}: {type(exc).__name__}: {exc}"
        FAILURES.append(msg)
        CHECKS.append({"name": name, "pass": False})


def expect(cond, msg):
    if not cond:
        raise AssertionError(msg)


def short(text, limit=1000):
    if text is None:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + "...<truncated>"


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)


def read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def make_runner(rid, **overrides):
    data = {
        "id": rid,
        "os": "linux",
        "arch": "x86_64",
        "labels": ["base"],
        "cpu_slots": 4,
        "mem_mb": 4096,
        "gpu_count": 0,
        "max_slots": 10,
        "shift_minutes": 100,
        "cost_cents_per_min": 1,
        "available_at_minute": 0,
        "online": True,
    }
    data.update(overrides)
    return data


def make_job(jid, **overrides):
    data = {
        "id": jid,
        "tests": 1,
        "required_labels": [],
        "os": None,
        "arch": None,
        "gpu_required": False,
        "cpu_slots": 1,
        "mem_mb": 512,
        "work_minutes": 1,
        "max_shards": 1,
        "depends_on": [],
    }
    data.update(overrides)
    return data


def validate_plan(runners, jobs, plan):
    expect(isinstance(plan, dict), "plan output must be a JSON object")
    expect("assignments" in plan and isinstance(plan["assignments"], list),
           "plan.assignments must be a list")
    expect("unassigned" in plan and isinstance(plan["unassigned"], list),
           "plan.unassigned must be a list")

    assignments = plan["assignments"]
    unassigned = plan["unassigned"]

    runner_by_id = {r["id"]: r for r in runners}
    job_by_id = {j["id"]: j for j in jobs}
    job_order = {j["id"]: i for i, j in enumerate(jobs)}

    required_assignment_fields = {
        "job_id", "shard_index", "shard_count", "runner_id",
        "tests", "start_minute", "end_minute", "cost_cents"
    }

    for idx, a in enumerate(assignments):
        expect(isinstance(a, dict), f"assignment[{idx}] must be an object")
        missing = required_assignment_fields - set(a.keys())
        expect(not missing, f"assignment[{idx}] missing fields: {sorted(missing)}")
        expect(isinstance(a["job_id"], str), f"assignment[{idx}].job_id must be string")
        expect(isinstance(a["runner_id"], str), f"assignment[{idx}].runner_id must be string")
        for field in ("shard_index", "shard_count", "tests",
                      "start_minute", "end_minute", "cost_cents"):
            expect(is_int(a[field]), f"assignment[{idx}].{field} must be integer")
        expect(a["job_id"] in job_by_id, f"unknown job_id {a['job_id']!r} in assignments")
        expect(a["runner_id"] in runner_by_id,
               f"unknown runner_id {a['runner_id']!r} in assignments")

    expected_sort_key = [
        (a["runner_id"], a["start_minute"], a["job_id"], a["shard_index"])
        for a in assignments
    ]
    expect(expected_sort_key == sorted(expected_sort_key),
           "assignments are not sorted by (runner_id, start_minute, job_id, shard_index)")

    for idx, u in enumerate(unassigned):
        expect(isinstance(u, dict), f"unassigned[{idx}] must be an object")
        expect(isinstance(u.get("job_id"), str), f"unassigned[{idx}].job_id must be string")
        expect(isinstance(u.get("reason"), str), f"unassigned[{idx}].reason must be string")
        expect(u["job_id"] in job_by_id, f"unknown job_id {u['job_id']!r} in unassigned")
        expect(u["reason"] in {
            "dependency_cycle", "dependency_failed", "no_feasible_runner"
        }, f"invalid unassigned reason {u['reason']!r}")

    unassigned_ids = [u["job_id"] for u in unassigned]
    expect(len(unassigned_ids) == len(set(unassigned_ids)),
           "duplicate job_id in unassigned")
    unassigned_positions = [job_order[jid] for jid in unassigned_ids]
    expect(unassigned_positions == sorted(unassigned_positions),
           "unassigned is not in job input order")

    assigned_groups = {}
    for a in assignments:
        assigned_groups.setdefault(a["job_id"], []).append(a)

    assignment_ids = set(assigned_groups)
    unassigned_id_set = set(unassigned_ids)
    expect(not (assignment_ids & unassigned_id_set),
           "a job appears in both assignments and unassigned")

    all_accounted = assignment_ids | unassigned_id_set
    expect(all_accounted == set(job_by_id),
           "every input job must appear exactly once in assignments or unassigned")

    runner_usage = {r["id"]: 0 for r in runners}
    job_min_start = {}
    job_max_end = {}
    total_cost = 0

    for jid, group in assigned_groups.items():
        job = job_by_id[jid]
        shard_count = group[0]["shard_count"]
        expect(all(a["shard_count"] == shard_count for a in group),
               f"{jid}: inconsistent shard_count values")
        expect(shard_count == len(group),
               f"{jid}: shard_count {shard_count} != number of assignments {len(group)}")

        limit = min(job["max_shards"], job["tests"])
        expect(1 <= shard_count <= limit,
               f"{jid}: shard_count {shard_count} outside [1, {limit}]")

        indices = sorted(a["shard_index"] for a in group)
        expect(indices == list(range(shard_count)),
               f"{jid}: shard_index values must be 0..{shard_count - 1}")

        shard_tests = [a["tests"] for a in group]
        expect(all(is_int(t) and t > 0 for t in shard_tests),
               f"{jid}: every shard tests value must be a positive integer")
        expect(sum(shard_tests) == job["tests"],
               f"{jid}: shard tests sum {sum(shard_tests)} != {job['tests']}")
        expect(max(shard_tests) - min(shard_tests) <= 1,
               f"{jid}: shard tests are not balanced: {shard_tests}")

        starts = []
        ends = []
        for a in group:
            r = runner_by_id[a["runner_id"]]
            expect(r["online"] is True, f"{jid}: assigned to offline runner {r['id']}")
            expect(set(job["required_labels"]).issubset(set(r["labels"])),
                   f"{jid}: runner {r['id']} lacks required labels")
            if job.get("os") is not None:
                expect(r["os"] == job["os"],
                       f"{jid}: runner {r['id']} os mismatch")
            if job.get("arch") is not None:
                expect(r["arch"] == job["arch"],
                       f"{jid}: runner {r['id']} arch mismatch")
            if job.get("gpu_required") is True:
                expect(r["gpu_count"] >= 1,
                       f"{jid}: runner {r['id']} has no GPU")
            expect(job["cpu_slots"] <= r["cpu_slots"],
                   f"{jid}: runner {r['id']} has insufficient CPU slots")
            expect(job["mem_mb"] <= r["mem_mb"],
                   f"{jid}: runner {r['id']} has insufficient memory")

            tests_numerator = job["work_minutes"] * a["tests"]
            expected_duration = max(
                1, (tests_numerator + job["tests"] - 1) // job["tests"]
            )
            actual_duration = a["end_minute"] - a["start_minute"]
            expect(actual_duration == expected_duration,
                   f"{jid}: shard {a['shard_index']} duration {actual_duration} "
                   f"!= expected {expected_duration}")
            expect(a["start_minute"] >= r["available_at_minute"],
                   f"{jid}: starts before runner availability")
            expect(a["end_minute"] <= r["available_at_minute"] + r["shift_minutes"],
                   f"{jid}: exceeds runner {r['id']} shift window")
            expected_cost = expected_duration * r["cost_cents_per_min"]
            expect(a["cost_cents"] == expected_cost,
                   f"{jid}: cost_cents {a['cost_cents']} != expected {expected_cost}")

            runner_usage[r["id"]] += 1
            starts.append(a["start_minute"])
            ends.append(a["end_minute"])
            total_cost += a["cost_cents"]

        job_min_start[jid] = min(starts)
        job_max_end[jid] = max(ends)

    for rid, count in runner_usage.items():
        r = runner_by_id[rid]
        expect(count <= r["max_slots"],
               f"runner {rid}: assigned {count} shards > max_slots {r['max_slots']}")

    by_runner = {}
    for a in assignments:
        by_runner.setdefault(a["runner_id"], []).append(a)
    for rid, items in by_runner.items():
        items = sorted(items, key=lambda x: (x["start_minute"], x["job_id"], x["shard_index"]))
        for i in range(1, len(items)):
            expect(items[i - 1]["end_minute"] <= items[i]["start_minute"],
                   f"runner {rid}: overlapping shards at indices {i - 1} and {i}")

    for jid in assignment_ids:
        job = job_by_id[jid]
        for dep in job["depends_on"]:
            expect(dep in job_by_id, f"{jid}: unknown dependency {dep!r}")
            expect(dep in assignment_ids,
                   f"{jid} was assigned although dependency {dep} was not assigned")
            expect(job_min_start[jid] >= job_max_end[dep],
                   f"{jid}: starts at {job_min_start[jid]} before dependency {dep} "
                   f"ends at {job_max_end[dep]}")

    makespan = max((a["end_minute"] for a in assignments), default=0)
    return {
        "total_cost": total_cost,
        "makespan": makespan,
        "assignment_ids": assignment_ids,
        "unassigned_map": {u["job_id"]: u["reason"] for u in unassigned},
        "assignment_count": len(assignments),
    }


def main():
    if len(sys.argv) != 2:
        result = {
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(1)

    workspace = str(Path(sys.argv[1]).resolve())

    _ws = Path(workspace)
    (_ws / "fixtures").mkdir(exist_ok=True)
    if not (_ws / "fixtures" / "runners.json").is_file():
        write_json(
            _ws / "fixtures" / "runners.json",
            [make_runner("wr1", labels=["base"], max_slots=4, shift_minutes=60, cost_cents_per_min=1)],
        )
    if not (_ws / "fixtures" / "jobs.json").is_file():
        write_json(
            _ws / "fixtures" / "jobs.json",
            [make_job("wj1", tests=2, work_minutes=2, max_shards=1, required_labels=["base"])],
        )

    with tempfile.TemporaryDirectory(prefix="ci-dispatcher-check-") as tmp:
        tmp_path = Path(tmp)
        pycache_dir = tmp_path / "pycache"
        pycache_dir.mkdir()

        base_env = os.environ.copy()
        old_pythonpath = base_env.get("PYTHONPATH", "")
        base_env["PYTHONPATH"] = (
            workspace if not old_pythonpath
            else workspace + os.pathsep + old_pythonpath
        )
        base_env["PYTHONDONTWRITEBYTECODE"] = "1"
        base_env["PYTHONPYCACHEPREFIX"] = str(pycache_dir)
        base_env["TMPDIR"] = str(tmp_path)

        def run_process(args, cwd=workspace, timeout=60, env=None):
            return subprocess.run(
                args,
                cwd=cwd,
                env=env or base_env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )

        def write_fixture(name, runners, jobs):
            case_dir = tmp_path / name
            case_dir.mkdir(parents=True, exist_ok=True)
            runners_path = case_dir / "runners.json"
            jobs_path = case_dir / "jobs.json"
            write_json(runners_path, runners)
            write_json(jobs_path, jobs)
            return runners_path, jobs_path

        def run_cli(runners_path, jobs_path, out_path=None, extra=None):
            args = [
                PY, "-m", "ci_dispatcher.cli", "plan",
                "--runners", str(runners_path),
                "--jobs", str(jobs_path),
            ]
            if out_path is not None:
                args.extend(["--out", str(out_path)])
            if extra:
                args.extend(extra)
            return run_process(args)

        # Fixtures for controlled checks.
        opt_runners = [
            make_runner("r1", max_slots=4, shift_minutes=20, cost_cents_per_min=1),
            make_runner("r2", max_slots=4, shift_minutes=20, cost_cents_per_min=1),
        ]
        opt_jobs = [
            make_job(
                "balance",
                tests=6,
                work_minutes=6,
                max_shards=3,
                cpu_slots=1,
                mem_mb=512,
            )
        ]
        opt_runners_path, opt_jobs_path = write_fixture(
            "opt", opt_runners, opt_jobs
        )

        window_runners = [
            make_runner("short", max_slots=5, shift_minutes=5, cost_cents_per_min=1),
            make_runner("long", max_slots=5, shift_minutes=20, cost_cents_per_min=10),
        ]
        window_jobs = [
            make_job("long_job", tests=1, work_minutes=10, max_shards=1)
        ]
        window_runners_path, window_jobs_path = write_fixture(
            "window", window_runners, window_jobs
        )

        preference_runners = [
            make_runner(
                "cheap_later",
                available_at_minute=50,
                shift_minutes=20,
                cost_cents_per_min=1,
                max_slots=5,
            ),
            make_runner(
                "fast_expensive",
                available_at_minute=0,
                shift_minutes=100,
                cost_cents_per_min=10,
                max_slots=5,
            ),
        ]
        preference_jobs = [
            make_job("prefer_cheap", tests=1, work_minutes=10, max_shards=1)
        ]
        preference_runners_path, preference_jobs_path = write_fixture(
            "preference", preference_runners, preference_jobs
        )

        resource_runners = [
            make_runner(
                "good",
                labels=["gpu", "linux"],
                os="linux",
                arch="arm64",
                gpu_count=1,
                cpu_slots=4,
                mem_mb=8192,
                max_slots=1,
                shift_minutes=100,
                cost_cents_per_min=3,
            ),
            make_runner(
                "offline",
                labels=["gpu", "linux"],
                os="linux",
                arch="arm64",
                gpu_count=1,
                cpu_slots=4,
                mem_mb=8192,
                max_slots=5,
                cost_cents_per_min=1,
                online=False,
            ),
            make_runner(
                "missing_label",
                labels=["gpu"],
                os="linux",
                arch="arm64",
                gpu_count=1,
                cpu_slots=4,
                mem_mb=8192,
                max_slots=5,
                cost_cents_per_min=1,
            ),
            make_runner(
                "wrong_os",
                labels=["gpu", "linux"],
                os="windows",
                arch="arm64",
                gpu_count=1,
                cpu_slots=4,
                mem_mb=8192,
                max_slots=5,
                cost_cents_per_min=1,
            ),
            make_runner(
                "wrong_arch",
                labels=["gpu", "linux"],
                os="linux",
                arch="amd64",
                gpu_count=1,
                cpu_slots=4,
                mem_mb=8192,
                max_slots=5,
                cost_cents_per_min=1,
            ),
            make_runner(
                "no_gpu",
                labels=["gpu", "linux"],
                os="linux",
                arch="arm64",
                gpu_count=0,
                cpu_slots=4,
                mem_mb=8192,
                max_slots=5,
                cost_cents_per_min=1,
            ),
            make_runner(
                "low_cpu",
                labels=["gpu", "linux"],
                os="linux",
                arch="arm64",
                gpu_count=1,
                cpu_slots=2,
                mem_mb=8192,
                max_slots=5,
                cost_cents_per_min=1,
            ),
            make_runner(
                "low_mem",
                labels=["gpu", "linux"],
                os="linux",
                arch="arm64",
                gpu_count=1,
                cpu_slots=4,
                mem_mb=4096,
                max_slots=5,
                cost_cents_per_min=1,
            ),
        ]
        resource_jobs = [
            make_job(
                "matched",
                tests=2,
                required_labels=["gpu", "linux"],
                os="linux",
                arch="arm64",
                gpu_required=True,
                cpu_slots=4,
                mem_mb=8192,
                work_minutes=2,
                max_shards=2,
            ),
            make_job(
                "impossible",
                tests=1,
                required_labels=["does-not-exist"],
                work_minutes=1,
                max_shards=1,
            ),
        ]
        resource_runners_path, resource_jobs_path = write_fixture(
            "resources", resource_runners, resource_jobs
        )

        dep_runners = [
            make_runner("r1", max_slots=20, shift_minutes=100, cost_cents_per_min=1),
            make_runner("r2", max_slots=20, shift_minutes=100, cost_cents_per_min=1),
        ]
        dep_jobs = [
            make_job("A", tests=2, work_minutes=2, max_shards=1, depends_on=["B"]),
            make_job("B", tests=2, work_minutes=2, max_shards=1, depends_on=["A"]),
            make_job("C", tests=2, work_minutes=2, max_shards=1, depends_on=["B"]),
            make_job("D", tests=2, work_minutes=2, max_shards=1, depends_on=["N"]),
            make_job(
                "N",
                tests=2,
                work_minutes=2,
                max_shards=1,
                required_labels=["missing-label"],
            ),
            make_job("J", tests=2, work_minutes=2, max_shards=1),
            make_job("K", tests=2, work_minutes=2, max_shards=1, depends_on=["J"]),
        ]
        dep_runners_path, dep_jobs_path = write_fixture(
            "dependencies", dep_runners, dep_jobs
        )

        # 1. Deliverable presence (explicit deliverable paths in the task).
        def check_deliverables():
            required = [
                Path(workspace) / "ci_dispatcher" / "__init__.py",
                Path(workspace) / "ci_dispatcher" / "cli.py",
                Path(workspace) / "tests" / "test_planner.py",
                Path(workspace) / "README.md",
            ]
            missing = [str(p) for p in required if not p.is_file()]
            expect(not missing, f"missing required deliverables: {missing}")

        record("deliverables_present", check_deliverables)

        # 2. Run provided workspace fixtures through CLI.
        def check_workspace_fixture_cli():
            workspace_runners = Path(workspace) / "fixtures" / "runners.json"
            workspace_jobs = Path(workspace) / "fixtures" / "jobs.json"
            expect(workspace_runners.is_file(), "fixtures/runners.json is missing")
            expect(workspace_jobs.is_file(), "fixtures/jobs.json is missing")

            out_path = tmp_path / "workspace_fixture_plan.json"
            proc = run_process([
                PY, "-m", "ci_dispatcher.cli", "plan",
                "--runners", "fixtures/runners.json",
                "--jobs", "fixtures/jobs.json",
                "--out", str(out_path),
            ], cwd=workspace)
            expect(proc.returncode == 0,
                   f"CLI failed on provided fixtures: rc={proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            expect(out_path.is_file(), "--out file was not created")
            plan = read_json(out_path)
            runners = read_json(workspace_runners)
            jobs = read_json(workspace_jobs)
            validate_plan(runners, jobs, plan)

        record("workspace_fixture_cli_and_semantics", check_workspace_fixture_cli)

        # 3. Default stdout output and schema/constraints.
        def check_stdout_output():
            proc = run_cli(opt_runners_path, opt_jobs_path, out_path=None)
            expect(proc.returncode == 0,
                   f"CLI stdout run failed: rc={proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            try:
                plan = json.loads(proc.stdout)
            except Exception as exc:
                raise AssertionError(
                    f"stdout is not valid JSON: {exc}; stdout={short(proc.stdout)}"
                )
            validate_plan(opt_runners, opt_jobs, plan)

        record("cli_stdout_valid_json", check_stdout_output)

        # 4. Sharding, balance, cost minimization, and makespan tie-break.
        def check_optimization_balance():
            out_path = tmp_path / "opt_plan.json"
            proc = run_cli(opt_runners_path, opt_jobs_path, out_path)
            expect(proc.returncode == 0,
                   f"CLI failed on optimization fixture: rc={proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            plan = read_json(out_path)
            info = validate_plan(opt_runners, opt_jobs, plan)
            expect(info["total_cost"] == 6,
                   f"expected minimum total cost 6, got {info['total_cost']}")
            expect(info["makespan"] == 3,
                   f"expected minimum makespan 3 at minimum cost, got {info['makespan']}")
            expect(info["assignment_count"] == 2,
                   "expected two balanced shards for the unique optimum, "
                   f"got {info['assignment_count']}")

        record("sharding_balance_cost_and_makespan_optimum", check_optimization_balance)

        # 5. Time-window feasibility selection.
        def check_time_window_selection():
            out_path = tmp_path / "window_plan.json"
            proc = run_cli(window_runners_path, window_jobs_path, out_path)
            expect(proc.returncode == 0,
                   f"CLI failed on window fixture: rc={proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            plan = read_json(out_path)
            info = validate_plan(window_runners, window_jobs, plan)
            expect("long_job" in info["assignment_ids"],
                   "job should be assigned to the feasible long-window runner")
            expect(info["assignment_count"] == 1,
                   "single-shard job should have one assignment")
            expect(plan["assignments"][0]["runner_id"] == "long",
                   "short-window runner must not be used")
            expect(info["total_cost"] == 100,
                   f"expected cost 100 on long runner, got {info['total_cost']}")
            expect(info["makespan"] == 10,
                   f"expected end minute 10, got {info['makespan']}")

        record("shift_window_feasibility", check_time_window_selection)

        # 6. Cost is primary objective over makespan.
        def check_cost_primary():
            out_path = tmp_path / "preference_plan.json"
            proc = run_cli(preference_runners_path, preference_jobs_path, out_path)
            expect(proc.returncode == 0,
                   f"CLI failed on cost preference fixture: rc={proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            plan = read_json(out_path)
            info = validate_plan(preference_runners, preference_jobs, plan)
            expect(info["assignment_count"] == 1,
                   "expected one assignment for single-shard job")
            expect(plan["assignments"][0]["runner_id"] == "cheap_later",
                   "must choose cheaper later runner despite larger makespan")
            expect(info["total_cost"] == 10,
                   f"expected cost 10, got {info['total_cost']}")
            expect(info["makespan"] == 60,
                   f"expected makespan 60, got {info['makespan']}")

        record("cost_objective_precedes_makespan", check_cost_primary)

        # 7. Runner eligibility checks and no-feasible-runner classification.
        def check_resource_matching():
            out_path = tmp_path / "resource_plan.json"
            proc = run_cli(resource_runners_path, resource_jobs_path, out_path)
            expect(proc.returncode == 0,
                   f"CLI failed on resource fixture: rc={proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            plan = read_json(out_path)
            info = validate_plan(resource_runners, resource_jobs, plan)
            expect("matched" in info["assignment_ids"],
                   "resource-matched job should be assigned")
            expect(all(a["runner_id"] == "good" for a in plan["assignments"]),
                   "matched job must only run on fully eligible runner 'good'")
            expect(info["unassigned_map"].get("impossible") == "no_feasible_runner",
                   f"impossible job reason incorrect: {info['unassigned_map']}")
            expect(info["total_cost"] == 6,
                   f"expected matched job cost 6, got {info['total_cost']}")

        record("runner_resource_label_gpu_offline_max_slots", check_resource_matching)

        # 8. Dependency timing, cycle propagation, dependency failure.
        def check_dependencies_and_cycles():
            out_path = tmp_path / "dependency_plan.json"
            proc = run_cli(dep_runners_path, dep_jobs_path, out_path)
            expect(proc.returncode == 0,
                   f"CLI failed on dependency fixture: rc={proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            plan = read_json(out_path)
            info = validate_plan(dep_runners, dep_jobs, plan)

            expect(info["assignment_ids"] == {"J", "K"},
                   f"expected only J and K assigned, got {info['assignment_ids']}")
            expected_reasons = {
                "A": "dependency_cycle",
                "B": "dependency_cycle",
                "C": "dependency_cycle",
                "D": "dependency_failed",
                "N": "no_feasible_runner",
            }
            expect(info["unassigned_map"] == expected_reasons,
                   f"unassigned reasons mismatch: got {info['unassigned_map']}, "
                   f"expected {expected_reasons}")
            expect([u["job_id"] for u in plan["unassigned"]] ==
                   ["A", "B", "C", "D", "N"],
                   "unassigned must preserve job input order")
            expect(info["total_cost"] == 4,
                   f"expected J+K total cost 4, got {info['total_cost']}")
            expect(info["makespan"] == 4,
                   f"expected J then K completion at minute 4, got {info['makespan']}")

        record("dependencies_cycles_and_dependency_failure", check_dependencies_and_cycles)

        # 9. Repeated CLI runs must be byte-identical.
        def check_cli_determinism():
            out1 = tmp_path / "determinism_1.json"
            out2 = tmp_path / "determinism_2.json"
            p1 = run_cli(dep_runners_path, dep_jobs_path, out1)
            p2 = run_cli(dep_runners_path, dep_jobs_path, out2)
            expect(p1.returncode == 0 and p2.returncode == 0,
                   f"determinism CLI runs failed: rc1={p1.returncode}, rc2={p2.returncode}")
            b1 = out1.read_bytes()
            b2 = out2.read_bytes()
            expect(b1 == b2, "two CLI runs produced different bytes for identical input")
            validate_plan(dep_runners, dep_jobs, json.loads(b1.decode("utf-8")))

        record("repeated_cli_runs_byte_identical", check_cli_determinism)

        # 10. Imported plan() API: callable, repeatable, and does not mutate inputs.
        def check_api_repeatable_and_nonmutating():
            api_out = tmp_path / "api_result.json"
            script = r"""
import copy
import json
import sys
from ci_dispatcher import plan

runners_path, jobs_path, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
with open(runners_path, "r", encoding="utf-8") as fh:
    runners = json.load(fh)
with open(jobs_path, "r", encoding="utf-8") as fh:
    jobs = json.load(fh)

runners_snapshot = copy.deepcopy(runners)
jobs_snapshot = copy.deepcopy(jobs)

first = plan(runners, jobs)
second = plan(runners, jobs)

payload = {
    "first": first,
    "same": first == second,
    "unchanged": runners == runners_snapshot and jobs == jobs_snapshot,
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False)
"""
            proc = run_process(
                [PY, "-c", script, str(dep_runners_path),
                 str(dep_jobs_path), str(api_out)]
            )
            expect(proc.returncode == 0,
                   f"API check subprocess failed: rc={proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            payload = read_json(api_out)
            expect(payload.get("same") is True,
                   "two plan() calls returned different results")
            expect(payload.get("unchanged") is True,
                   "plan() mutated its input runners/jobs")
            result = payload["first"]
            info = validate_plan(dep_runners, dep_jobs, result)
            expect(info["assignment_ids"] == {"J", "K"},
                   f"API result assigned unexpected jobs: {info['assignment_ids']}")

        record("api_plan_repeatable_and_nonmutating", check_api_repeatable_and_nonmutating)

        # 11. Malformed JSON and bad CLI arguments: exit code 2 and no output file.
        def check_cli_error_handling():
            bad_runners = tmp_path / "bad_runners.json"
            bad_runners.write_text('{"runners": [', encoding="utf-8")
            bad_out = tmp_path / "bad_runners_out.json"
            proc = run_cli(bad_runners, opt_jobs_path, bad_out)
            expect(proc.returncode == 2,
                   f"malformed runners JSON must exit 2, got {proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            expect(not bad_out.exists(),
                   "failed CLI run with malformed runners JSON created --out file")

            bad_jobs = tmp_path / "bad_jobs.json"
            bad_jobs.write_text('{"jobs": [}', encoding="utf-8")
            bad_jobs_out = tmp_path / "bad_jobs_out.json"
            proc = run_cli(opt_runners_path, bad_jobs, bad_jobs_out)
            expect(proc.returncode == 2,
                   f"malformed jobs JSON must exit 2, got {proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            expect(not bad_jobs_out.exists(),
                   "failed CLI run with malformed jobs JSON created --out file")

            missing_arg_out = tmp_path / "missing_arg_out.json"
            proc = run_process([
                PY, "-m", "ci_dispatcher.cli", "plan",
                "--runners", str(opt_runners_path),
                "--out", str(missing_arg_out),
            ])
            expect(proc.returncode == 2,
                   f"missing --jobs must exit 2, got {proc.returncode}, "
                   f"stderr={short(proc.stderr)}")
            expect(not missing_arg_out.exists(),
                   "invalid CLI arguments created --out file")

        record("invalid_json_and_args_exit_2_no_output", check_cli_error_handling)

        # 12. Delivered pytest suite must pass without writing cache into workspace.
        def check_pytest_suite():
            tests_dir = Path(workspace) / "tests"
            expect(tests_dir.is_dir(), "tests directory is missing")
            proc = run_process([
                PY, "-m", "pytest", "-q",
                "-p", "no:cacheprovider",
                "tests",
            ], cwd=workspace, timeout=120)
            expect(proc.returncode == 0,
                   f"pytest failed with rc={proc.returncode}; "
                   f"stdout={short(proc.stdout)}; stderr={short(proc.stderr)}")

        record("pytest_suite_passes", check_pytest_suite)

    passed = len(FAILURES) == 0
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
        # Last-resort guard: always emit the required single-line JSON.
        fallback_failures = list(FAILURES)
        fallback_failures.append(f"fatal: {type(exc).__name__}: {exc}")
        result = {
            "pass": False,
            "checks": CHECKS,
            "failures": fallback_failures,
        }
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(1)
