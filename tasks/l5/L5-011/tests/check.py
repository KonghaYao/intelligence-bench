import sys
import os
import json
import math
import time
import shutil
import shlex
import tempfile
import subprocess
from pathlib import Path

CHECKS = []
FAILURES = []


def record(name, passed, detail=""):
    ok = bool(passed)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        FAILURES.append(f"{name}: {detail}" if detail else name)
    return ok


def proc_brief(p):
    try:
        out = p.stdout.decode("utf-8", errors="replace")
    except Exception:
        out = repr(getattr(p, "stdout", None))
    try:
        err = p.stderr.decode("utf-8", errors="replace")
    except Exception:
        err = repr(getattr(p, "stderr", None))
    return f"rc={p.returncode}, stdout={out[:300]!r}, stderr={err[:300]!r}"


def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def write_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def normalize_report(report):
    r = json.loads(json.dumps(report))
    tasks = r.get("tasks")
    if isinstance(tasks, dict):
        for row in tasks.values():
            if isinstance(row, dict):
                if "started_at" in row:
                    row["started_at"] = None if row["started_at"] is None else 0.0
                if "finished_at" in row:
                    row["finished_at"] = None if row["finished_at"] is None else 0.0
    return json.dumps(r, ensure_ascii=False, separators=(",", ":"))


def main():
    if len(sys.argv) < 2:
        result = {
            "pass": False,
            "checks": [],
            "failures": ["usage: python3 check.py <workspace_dir>"],
        }
        print(json.dumps(result, ensure_ascii=False))
        return 1

    workspace = Path(sys.argv[1]).resolve()
    workflow = workspace / "workflow.py"

    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    def run_workflow(args, cwd=None, script=None, timeout=25):
        script_path = Path(script) if script is not None else workflow
        cmd = [sys.executable, str(script_path)] + [str(x) for x in args]
        return subprocess.run(
            cmd,
            cwd=str(cwd if cwd is not None else workspace),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )

    def guarded(name, fn):
        try:
            fn()
        except subprocess.TimeoutExpired as exc:
            record(name + "_no_timeout", False, f"timeout: {exc}")
        except Exception as exc:
            record(name + "_exception", False, f"{type(exc).__name__}: {exc}")

    record("deliverable_workflow_py_exists", workflow.is_file(), f"missing {workflow}")

    with tempfile.TemporaryDirectory(prefix="workflow_check_") as td:
        tmp = Path(td)

        # ------------------------------------------------------------
        # 1. Basic validate/plan contract, deterministic stdout, defaults.
        # ------------------------------------------------------------
        def test_basic_validate_plan():
            basic = {
                "max_parallel": 2,
                "tasks": [
                    {"id": "c", "cmd": "true", "depends_on": ["a", "b"]},
                    {"id": "b", "cmd": "true"},
                    {"id": "a", "cmd": "true"},
                ],
            }
            basic_path = tmp / "basic.json"
            write_json(basic_path, basic)

            v1 = run_workflow(["validate", str(basic_path)])
            record("basic_validate_exit_0", v1.returncode == 0, proc_brief(v1))
            try:
                vd = json.loads(v1.stdout.decode("utf-8"))
            except Exception as exc:
                vd = None
                record("basic_validate_stdout_json", False, f"{exc}; {proc_brief(v1)}")
            else:
                record("basic_validate_stdout_json", True)
            if vd is not None:
                record("basic_validate_valid_true", vd.get("valid") is True, repr(vd))
                record(
                    "basic_validate_waves",
                    vd.get("waves") == [["a", "b"], ["c"]],
                    repr(vd.get("waves")),
                )
                record(
                    "basic_validate_order",
                    vd.get("order") == ["a", "b", "c"],
                    repr(vd.get("order")),
                )

            v2 = run_workflow(["validate", str(basic_path)])
            record(
                "validate_repeated_stdout_bytes_identical",
                v1.stdout == v2.stdout and v1.returncode == v2.returncode,
                f"first={v1.stdout[:200]!r}, second={v2.stdout[:200]!r}",
            )

            p1 = run_workflow(["plan", str(basic_path)])
            record("basic_plan_exit_0", p1.returncode == 0, proc_brief(p1))
            try:
                pd = json.loads(p1.stdout.decode("utf-8"))
            except Exception as exc:
                pd = None
                record("basic_plan_stdout_json", False, f"{exc}; {proc_brief(p1)}")
            else:
                record("basic_plan_stdout_json", True)
            if pd is not None:
                record(
                    "basic_plan_waves",
                    pd.get("waves") == [["a", "b"], ["c"]],
                    repr(pd.get("waves")),
                )
                record(
                    "basic_plan_max_parallel",
                    pd.get("max_parallel") == 2,
                    repr(pd.get("max_parallel")),
                )

            p2 = run_workflow(["plan", str(basic_path)])
            record(
                "plan_repeated_stdout_bytes_identical",
                p1.stdout == p2.stdout and p1.returncode == p2.returncode,
                f"first={p1.stdout[:200]!r}, second={p2.stdout[:200]!r}",
            )

            default_spec = {
                "tasks": [
                    {"id": "c", "cmd": "true", "depends_on": ["a", "b"]},
                    {"id": "b", "cmd": "true"},
                    {"id": "a", "cmd": "true"},
                ]
            }
            default_path = tmp / "default_max_parallel.json"
            write_json(default_path, default_spec)
            pdefault = run_workflow(["plan", str(default_path)])
            record("default_max_parallel_plan_exit_0", pdefault.returncode == 0, proc_brief(pdefault))
            try:
                dpd = json.loads(pdefault.stdout.decode("utf-8"))
            except Exception as exc:
                dpd = None
                record("default_max_parallel_plan_json", False, f"{exc}; {proc_brief(pdefault)}")
            if dpd is not None:
                record(
                    "default_max_parallel_is_2",
                    dpd.get("max_parallel") == 2,
                    repr(dpd.get("max_parallel")),
                )

        guarded("basic_validate_plan", test_basic_validate_plan)

        # ------------------------------------------------------------
        # 2. Longest-predecessor wave layering and intra-wave sorting.
        # ------------------------------------------------------------
        def test_complex_waves():
            spec = {
                "max_parallel": 2,
                "tasks": [
                    {"id": "w", "cmd": "true", "depends_on": ["x", "y"]},
                    {"id": "y", "cmd": "true", "depends_on": ["z"]},
                    {"id": "z", "cmd": "true"},
                    {"id": "v", "cmd": "true", "depends_on": ["z"]},
                    {"id": "x", "cmd": "true"},
                ],
            }
            path = tmp / "complex_waves.json"
            write_json(path, spec)
            p = run_workflow(["validate", str(path)])
            record("complex_waves_exit_0", p.returncode == 0, proc_brief(p))
            try:
                d = json.loads(p.stdout.decode("utf-8"))
            except Exception as exc:
                d = None
                record("complex_waves_json", False, f"{exc}; {proc_brief(p)}")
            if d is not None:
                expected_waves = [["x", "z"], ["v", "y"], ["w"]]
                expected_order = ["x", "z", "v", "y", "w"]
                record("complex_waves_valid", d.get("valid") is True, repr(d))
                record("complex_waves_layers", d.get("waves") == expected_waves, repr(d.get("waves")))
                record("complex_waves_order", d.get("order") == expected_order, repr(d.get("order")))

        guarded("complex_waves", test_complex_waves)

        # ------------------------------------------------------------
        # 3. Invalid definitions: duplicate id, unknown dependency, cycle.
        #    validate/plan/run must exit 2 and run must not start tasks.
        # ------------------------------------------------------------
        def test_invalid_graphs():
            marker_cmd = lambda p: "printf x > " + shlex.quote(str(p))
            cases = {}

            dup_marker = tmp / "dup_marker"
            cases["duplicate_id"] = (
                {
                    "max_parallel": 2,
                    "tasks": [
                        {"id": "m", "cmd": marker_cmd(dup_marker)},
                        {"id": "d", "cmd": "true"},
                        {"id": "d", "cmd": "true"},
                    ],
                },
                dup_marker,
            )

            unknown_marker = tmp / "unknown_marker"
            cases["unknown_dependency"] = (
                {
                    "max_parallel": 2,
                    "tasks": [
                        {"id": "m", "cmd": marker_cmd(unknown_marker)},
                        {"id": "a", "cmd": "true", "depends_on": ["missing"]},
                    ],
                },
                unknown_marker,
            )

            cycle_marker = tmp / "cycle_marker"
            cases["cycle"] = (
                {
                    "max_parallel": 2,
                    "tasks": [
                        {"id": "m", "cmd": marker_cmd(cycle_marker)},
                        {"id": "a", "cmd": "true", "depends_on": ["b"]},
                        {"id": "b", "cmd": "true", "depends_on": ["a"]},
                    ],
                },
                cycle_marker,
            )

            for name, (spec, marker) in cases.items():
                marker.unlink(missing_ok=True)
                path = tmp / f"invalid_{name}.json"
                write_json(path, spec)

                v = run_workflow(["validate", str(path)])
                record(f"invalid_{name}_validate_exit_2", v.returncode == 2, proc_brief(v))
                try:
                    vd = json.loads(v.stdout.decode("utf-8"))
                except Exception as exc:
                    vd = None
                    record(f"invalid_{name}_validate_json", False, f"{exc}; {proc_brief(v)}")
                if vd is not None:
                    errors = vd.get("errors")
                    record(
                        f"invalid_{name}_validate_valid_false",
                        vd.get("valid") is False,
                        repr(vd),
                    )
                    record(
                        f"invalid_{name}_validate_errors_nonempty",
                        isinstance(errors, list) and len(errors) > 0,
                        repr(errors),
                    )

                pl = run_workflow(["plan", str(path)])
                record(f"invalid_{name}_plan_exit_2", pl.returncode == 2, proc_brief(pl))

                report = tmp / f"invalid_{name}_report.json"
                rp = run_workflow(["run", str(path), "--report", str(report)])
                record(f"invalid_{name}_run_exit_2", rp.returncode == 2, proc_brief(rp))
                record(
                    f"invalid_{name}_run_started_no_subprocess",
                    not marker.exists(),
                    f"marker unexpectedly exists: {marker}",
                )

        guarded("invalid_graphs", test_invalid_graphs)

        # ------------------------------------------------------------
        # 4. Schema/type validation.
        # ------------------------------------------------------------
        def test_schema_validation():
            marker = tmp / "schema_run_marker"
            marker_cmd = "printf x > " + shlex.quote(str(marker))

            schema_cases = {
                "max_parallel_zero": {"max_parallel": 0, "tasks": [{"id": "a", "cmd": "true"}]},
                "max_parallel_negative": {"max_parallel": -2, "tasks": [{"id": "a", "cmd": "true"}]},
                "max_parallel_float": {"max_parallel": 1.5, "tasks": [{"id": "a", "cmd": "true"}]},
                "max_parallel_string": {"max_parallel": "2", "tasks": [{"id": "a", "cmd": "true"}]},
                "max_parallel_bool": {"max_parallel": True, "tasks": [{"id": "a", "cmd": "true"}]},
                "tasks_not_array": {"max_parallel": 2, "tasks": {"id": "a", "cmd": "true"}},
                "tasks_missing": {"max_parallel": 2},
                "task_not_object": {"max_parallel": 2, "tasks": ["not-an-object"]},
                "id_not_string": {"max_parallel": 2, "tasks": [{"id": 1, "cmd": "true"}]},
                "missing_cmd": {"max_parallel": 2, "tasks": [{"id": "a"}]},
                "cmd_not_string": {"max_parallel": 2, "tasks": [{"id": "a", "cmd": 123}]},
                "depends_on_not_array": {
                    "max_parallel": 2,
                    "tasks": [{"id": "a", "cmd": "true", "depends_on": "b"}],
                },
                "depends_on_element_not_string": {
                    "max_parallel": 2,
                    "tasks": [{"id": "a", "cmd": "true", "depends_on": [1]}],
                },
                "checks_not_array": {
                    "max_parallel": 2,
                    "tasks": [{"id": "a", "cmd": "true", "checks": "false"}],
                },
                "checks_element_not_string": {
                    "max_parallel": 2,
                    "tasks": [{"id": "a", "cmd": "true", "checks": [1]}],
                },
                "root_not_object": ["not", "an", "object"],
            }

            for name, spec in schema_cases.items():
                path = tmp / f"schema_{name}.json"
                write_json(path, spec)

                v = run_workflow(["validate", str(path)])
                v_ok = v.returncode == 2
                if v_ok:
                    try:
                        vd = json.loads(v.stdout.decode("utf-8"))
                        v_ok = (
                            vd.get("valid") is False
                            and isinstance(vd.get("errors"), list)
                            and len(vd.get("errors")) > 0
                        )
                    except Exception:
                        v_ok = False
                record(f"schema_{name}_validate_rejected", v_ok, proc_brief(v))

                pl = run_workflow(["plan", str(path)])
                record(f"schema_{name}_plan_exit_2", pl.returncode == 2, proc_brief(pl))

            malformed = tmp / "malformed.json"
            malformed.write_text("{not valid json", encoding="utf-8")
            mv = run_workflow(["validate", str(malformed)])
            malformed_ok = mv.returncode == 2
            if malformed_ok:
                try:
                    md = json.loads(mv.stdout.decode("utf-8"))
                    malformed_ok = (
                        md.get("valid") is False
                        and isinstance(md.get("errors"), list)
                        and len(md.get("errors")) > 0
                    )
                except Exception:
                    malformed_ok = False
            record("malformed_json_validate_exit_2_json", malformed_ok, proc_brief(mv))
            mp = run_workflow(["plan", str(malformed)])
            record("malformed_json_plan_exit_2", mp.returncode == 2, proc_brief(mp))

            # Run must reject schema-invalid input before executing tasks.
            marker.unlink(missing_ok=True)
            run_invalid_spec = {
                "max_parallel": 0,
                "tasks": [
                    {"id": "m", "cmd": marker_cmd},
                    {"id": "a", "cmd": "true"},
                ],
            }
            run_invalid_path = tmp / "schema_run_invalid.json"
            write_json(run_invalid_path, run_invalid_spec)
            rr = run_workflow(
                ["run", str(run_invalid_path), "--report", str(tmp / "schema_run_report.json")]
            )
            record("schema_invalid_run_exit_2", rr.returncode == 2, proc_brief(rr))
            record(
                "schema_invalid_run_no_subprocess",
                not marker.exists(),
                f"marker unexpectedly exists: {marker}",
            )

        guarded("schema_validation", test_schema_validation)

        # ------------------------------------------------------------
        # 5. Real concurrency: max_parallel=2 overlaps; max_parallel=1 serial.
        # ------------------------------------------------------------
        def interval(report, tid):
            row = report.get("tasks", {}).get(tid, {})
            s = row.get("started_at")
            f = row.get("finished_at")
            if is_number(s) and is_number(f) and float(f) >= float(s):
                return float(s), float(f)
            return None

        def test_parallelism():
            spec_parallel = {
                "max_parallel": 2,
                "tasks": [
                    {"id": "a", "cmd": "sleep 0.3"},
                    {"id": "b", "cmd": "sleep 0.3"},
                ],
            }
            ppath = tmp / "parallel2.json"
            preport = tmp / "parallel2_report.json"
            write_json(ppath, spec_parallel)

            t0 = time.monotonic()
            p2 = run_workflow(["run", str(ppath), "--report", str(preport)])
            elapsed2 = time.monotonic() - t0
            record("parallel_max2_run_exit_0", p2.returncode == 0, proc_brief(p2))

            rep2 = None
            try:
                rep2 = json.loads(preport.read_text(encoding="utf-8"))
                record("parallel_max2_report_json", True)
            except Exception as exc:
                record("parallel_max2_report_json", False, f"{exc}")

            if rep2 is not None:
                ia = interval(rep2, "a")
                ib = interval(rep2, "b")
                record(
                    "parallel_max2_task_intervals_valid",
                    ia is not None and ib is not None,
                    f"a={ia}, b={ib}",
                )
                if ia is not None and ib is not None:
                    overlap = max(ia[0], ib[0]) < min(ia[1], ib[1])
                    speed_or_overlap = overlap or elapsed2 < 0.55
                    record(
                        "parallel_max2_overlap_or_under_0_55s",
                        speed_or_overlap,
                        f"overlap={overlap}, elapsed={elapsed2:.4f}",
                    )
                record("parallel_max2_elapsed_under_0_55s_or_overlap_checked", True)
                record(
                    "parallel_max2_summary",
                    rep2.get("summary")
                    == {"succeeded": 2, "failed": 0, "skipped": 0},
                    repr(rep2.get("summary")),
                )

            spec_serial = {
                "max_parallel": 1,
                "tasks": [
                    {"id": "a", "cmd": "sleep 0.3"},
                    {"id": "b", "cmd": "sleep 0.3"},
                ],
            }
            spath = tmp / "parallel1.json"
            sreport = tmp / "parallel1_report.json"
            write_json(spath, spec_serial)

            t0 = time.monotonic()
            p1 = run_workflow(["run", str(spath), "--report", str(sreport)])
            elapsed1 = time.monotonic() - t0
            record("parallel_max1_run_exit_0", p1.returncode == 0, proc_brief(p1))

            rep1 = None
            try:
                rep1 = json.loads(sreport.read_text(encoding="utf-8"))
                record("parallel_max1_report_json", True)
            except Exception as exc:
                record("parallel_max1_report_json", False, f"{exc}")

            if rep1 is not None:
                ia = interval(rep1, "a")
                ib = interval(rep1, "b")
                record(
                    "parallel_max1_task_intervals_valid",
                    ia is not None and ib is not None,
                    f"a={ia}, b={ib}",
                )
                if ia is not None and ib is not None:
                    non_overlap = ia[0] >= ib[1] or ib[0] >= ia[1]
                    record(
                        "parallel_max1_intervals_do_not_overlap",
                        non_overlap,
                        f"a={ia}, b={ib}",
                    )
                record(
                    "parallel_max1_elapsed_at_least_0_6s",
                    elapsed1 >= 0.6,
                    f"elapsed={elapsed1:.4f}",
                )
                record(
                    "parallel_max1_summary",
                    rep1.get("summary")
                    == {"succeeded": 2, "failed": 0, "skipped": 0},
                    repr(rep1.get("summary")),
                )

        guarded("parallelism", test_parallelism)

        # ------------------------------------------------------------
        # 6. Wave barrier: wave 1 waits for every task in wave 0,
        #    even when a task depends only on a fast task in wave 0.
        # ------------------------------------------------------------
        def test_wave_barrier():
            spec = {
                "max_parallel": 2,
                "tasks": [
                    {"id": "a", "cmd": "sleep 0.2"},
                    {"id": "b", "cmd": "true"},
                    {"id": "c", "cmd": "true", "depends_on": ["b"]},
                ],
            }
            path = tmp / "wave_barrier.json"
            report_path = tmp / "wave_barrier_report.json"
            write_json(path, spec)
            p = run_workflow(["run", str(path), "--report", str(report_path)])
            record("wave_barrier_run_exit_0", p.returncode == 0, proc_brief(p))
            try:
                rep = json.loads(report_path.read_text(encoding="utf-8"))
            except Exception as exc:
                rep = None
                record("wave_barrier_report_json", False, f"{exc}")

            if rep is not None:
                record(
                    "wave_barrier_report_waves",
                    rep.get("waves") == [["a", "b"], ["c"]],
                    repr(rep.get("waves")),
                )
                ia = interval(rep, "a")
                ib = interval(rep, "b")
                ic = interval(rep, "c")
                record(
                    "wave_barrier_intervals_valid",
                    ia is not None and ib is not None and ic is not None,
                    f"a={ia}, b={ib}, c={ic}",
                )
                if ia is not None and ib is not None and ic is not None:
                    wave0_finish = max(ia[1], ib[1])
                    record(
                        "wave1_starts_after_all_wave0_finished",
                        ic[0] >= wave0_finish - 1e-6,
                        f"c_start={ic[0]}, wave0_finish={wave0_finish}",
                    )

        guarded("wave_barrier", test_wave_barrier)

        # ------------------------------------------------------------
        # 7. Failure propagation, checks failure, independent branch continues.
        # ------------------------------------------------------------
        def test_failure_propagation():
            c_marker = tmp / "failed_dep_branch_should_not_run"
            d_marker = tmp / "independent_branch_ran"
            c_marker.unlink(missing_ok=True)
            d_marker.unlink(missing_ok=True)

            spec = {
                "max_parallel": 2,
                "tasks": [
                    {"id": "c", "cmd": "false", "depends_on": ["b"]},
                    {"id": "d", "cmd": "printf ok > " + shlex.quote(str(d_marker))},
                    {"id": "b", "cmd": "true", "checks": ["false"]},
                ],
            }
            # Replace c's intended marker-writing command by a marker-producing
            # command while preserving its nonzero dependency-failure behavior.
            spec["tasks"][0]["cmd"] = "printf BAD > " + shlex.quote(str(c_marker))

            path = tmp / "failure_propagation.json"
            report_path = tmp / "failure_propagation_report.json"
            write_json(path, spec)
            p = run_workflow(["run", str(path), "--report", str(report_path)])

            record("failure_propagation_run_exit_1", p.returncode == 1, proc_brief(p))
            try:
                rep = json.loads(report_path.read_text(encoding="utf-8"))
                record("failure_propagation_report_json", True)
            except Exception as exc:
                rep = None
                record("failure_propagation_report_json", False, f"{exc}")

            record("independent_d_command_executed", d_marker.exists(), f"missing {d_marker}")
            record("skipped_c_command_not_executed", not c_marker.exists(), f"exists {c_marker}")

            if rep is not None:
                record(
                    "failure_propagation_top_status_failed",
                    rep.get("status") == "failed",
                    repr(rep.get("status")),
                )
                record(
                    "failure_propagation_waves",
                    rep.get("waves") == [["b", "d"], ["c"]],
                    repr(rep.get("waves")),
                )

                tasks = rep.get("tasks", {})
                record(
                    "failure_propagation_task_keys_sorted",
                    isinstance(tasks, dict) and list(tasks.keys()) == ["b", "c", "d"],
                    repr(list(tasks.keys()) if isinstance(tasks, dict) else tasks),
                )
                b = tasks.get("b", {})
                c = tasks.get("c", {})
                d = tasks.get("d", {})

                record("failure_b_status_failed", b.get("status") == "failed", repr(b))
                record(
                    "failure_b_exit_code_nonzero_matches_false",
                    is_int(b.get("exit_code")) and b.get("exit_code") == 1,
                    repr(b),
                )
                record(
                    "failure_b_timestamps_present",
                    is_number(b.get("started_at")) and is_number(b.get("finished_at")),
                    repr(b),
                )

                record("skipped_c_status_skipped", c.get("status") == "skipped", repr(c))
                record(
                    "skipped_c_null_runtime_fields",
                    c.get("exit_code") is None
                    and c.get("started_at") is None
                    and c.get("finished_at") is None,
                    repr(c),
                )

                record("independent_d_status_success", d.get("status") == "success", repr(d))
                record("independent_d_exit_code_zero", d.get("exit_code") == 0, repr(d))
                record(
                    "failure_propagation_summary",
                    rep.get("summary")
                    == {"succeeded": 1, "failed": 1, "skipped": 1},
                    repr(rep.get("summary")),
                )

        guarded("failure_propagation", test_failure_propagation)

        # ------------------------------------------------------------
        # 8. Checks execute sequentially after cmd; first failing check stops
        #    later checks; failed cmd prevents checks from running.
        # ------------------------------------------------------------
        def test_checks_semantics():
            check_marker = tmp / "checks_order_marker"
            cmd_fail_check_marker = tmp / "cmd_fail_check_marker"
            check_marker.unlink(missing_ok=True)
            cmd_fail_check_marker.unlink(missing_ok=True)

            spec = {
                "max_parallel": 2,
                "tasks": [
                    {
                        "id": "t1",
                        "cmd": "true",
                        "checks": [
                            "printf A >> " + shlex.quote(str(check_marker)),
                            "printf B >> " + shlex.quote(str(check_marker)),
                            "false",
                            "printf C >> " + shlex.quote(str(check_marker)),
                        ],
                    },
                    {
                        "id": "t2",
                        "cmd": "exit 7",
                        "checks": [
                            "printf X > " + shlex.quote(str(cmd_fail_check_marker))
                        ],
                    },
                ],
            }
            path = tmp / "checks_semantics.json"
            report_path = tmp / "checks_semantics_report.json"
            write_json(path, spec)

            p = run_workflow(["run", str(path), "--report", str(report_path)])
            record("checks_semantics_run_exit_1", p.returncode == 1, proc_brief(p))
            try:
                rep = json.loads(report_path.read_text(encoding="utf-8"))
            except Exception as exc:
                rep = None
                record("checks_semantics_report_json", False, f"{exc}")

            content = check_marker.read_text(encoding="utf-8") if check_marker.exists() else None
            record(
                "checks_execute_in_order_and_stop_on_failure",
                content == "AB",
                f"content={content!r}",
            )
            record(
                "failed_cmd_does_not_run_checks",
                not cmd_fail_check_marker.exists(),
                f"exists {cmd_fail_check_marker}",
            )

            if rep is not None:
                t1 = rep.get("tasks", {}).get("t1", {})
                t2 = rep.get("tasks", {}).get("t2", {})
                record("checks_failure_task_failed", t1.get("status") == "failed", repr(t1))
                record(
                    "checks_failure_exit_code_1",
                    t1.get("exit_code") == 1,
                    repr(t1),
                )
                record("cmd_failure_task_failed", t2.get("status") == "failed", repr(t2))
                record(
                    "cmd_failure_exit_code_7",
                    t2.get("exit_code") == 7,
                    repr(t2),
                )
                record(
                    "checks_semantics_summary",
                    rep.get("summary")
                    == {"succeeded": 0, "failed": 2, "skipped": 0},
                    repr(rep.get("summary")),
                )

        guarded("checks_semantics", test_checks_semantics)

        # ------------------------------------------------------------
        # 9. Full report schema, summary, task ordering, timestamps,
        #    command cwd, and deterministic content excluding timestamps.
        # ------------------------------------------------------------
        def test_report_contract_and_repeatability():
            cwd_marker = tmp / "cwd_marker"
            cwd_marker.unlink(missing_ok=True)

            spec = {
                "max_parallel": 2,
                "tasks": [
                    {"id": "gamma", "cmd": "true", "depends_on": ["alpha", "beta"]},
                    {"id": "beta", "cmd": "true"},
                    {
                        "id": "alpha",
                        "cmd": "pwd -P > " + shlex.quote(str(cwd_marker)),
                    },
                ],
            }
            path = tmp / "report_contract.json"
            r1path = tmp / "report_contract_1.json"
            r2path = tmp / "report_contract_2.json"
            write_json(path, spec)

            p1 = run_workflow(["run", str(path), "--report", str(r1path)])
            p2 = run_workflow(["run", str(path), "--report", str(r2path)])
            record("report_contract_run1_exit_0", p1.returncode == 0, proc_brief(p1))
            record("report_contract_run2_exit_0", p2.returncode == 0, proc_brief(p2))

            rep1 = None
            rep2 = None
            try:
                rep1 = json.loads(r1path.read_text(encoding="utf-8"))
                record("report_contract_run1_json", True)
            except Exception as exc:
                record("report_contract_run1_json", False, f"{exc}")
            try:
                rep2 = json.loads(r2path.read_text(encoding="utf-8"))
                record("report_contract_run2_json", True)
            except Exception as exc:
                record("report_contract_run2_json", False, f"{exc}")

            cwd_value = cwd_marker.read_text(encoding="utf-8").strip() if cwd_marker.exists() else None
            record(
                "task_cmd_runs_in_workspace_cwd",
                cwd_value == str(workspace),
                f"cwd={cwd_value!r}, expected={str(workspace)!r}",
            )

            if rep1 is not None:
                record(
                    "report_required_top_level_fields",
                    all(k in rep1 for k in ("status", "waves", "tasks", "summary")),
                    repr(rep1),
                )
                record("report_status_success", rep1.get("status") == "success", repr(rep1.get("status")))
                record(
                    "report_waves_sorted_and_correct",
                    rep1.get("waves") == [["alpha", "beta"], ["gamma"]],
                    repr(rep1.get("waves")),
                )
                record(
                    "report_summary_success_counts",
                    rep1.get("summary")
                    == {"succeeded": 3, "failed": 0, "skipped": 0},
                    repr(rep1.get("summary")),
                )

                tasks = rep1.get("tasks", {})
                record(
                    "report_task_keys_sorted",
                    isinstance(tasks, dict) and list(tasks.keys()) == ["alpha", "beta", "gamma"],
                    repr(list(tasks.keys()) if isinstance(tasks, dict) else tasks),
                )

                fields_ok = True
                field_detail = ""
                if not isinstance(tasks, dict):
                    fields_ok = False
                    field_detail = f"tasks not dict: {type(tasks)}"
                else:
                    for tid in ("alpha", "beta", "gamma"):
                        row = tasks.get(tid)
                        if not isinstance(row, dict):
                            fields_ok = False
                            field_detail = f"{tid} missing/not dict"
                            break
                        if not all(
                            k in row for k in ("status", "exit_code", "started_at", "finished_at")
                        ):
                            fields_ok = False
                            field_detail = f"{tid} missing fields: {row!r}"
                            break
                        if row.get("status") != "success" or row.get("exit_code") != 0:
                            fields_ok = False
                            field_detail = f"{tid} status/exit mismatch: {row!r}"
                            break
                        s = row.get("started_at")
                        f = row.get("finished_at")
                        if not (isinstance(s, float) and isinstance(f, float)):
                            fields_ok = False
                            field_detail = f"{tid} timestamps not float: {row!r}"
                            break
                        if not (math.isfinite(s) and math.isfinite(f) and s > 0 and f >= s):
                            fields_ok = False
                            field_detail = f"{tid} bad timestamp values: {row!r}"
                            break
                record("report_all_task_fields_and_values_valid", fields_ok, field_detail)

            if rep1 is not None and rep2 is not None:
                record(
                    "report_repeat_stable_excluding_timestamps",
                    normalize_report(rep1) == normalize_report(rep2),
                    "normalized reports differ",
                )

        guarded("report_contract_and_repeatability", test_report_contract_and_repeatability)

        # ------------------------------------------------------------
        # 10. Default report path when --report is omitted.
        #     Run an isolated copy in a temporary directory so no file is
        #     ever written into the workspace.
        # ------------------------------------------------------------
        def test_default_report():
            isolated = tmp / "default_report_isolated"
            isolated.mkdir()
            copied_workflow = isolated / "workflow.py"
            shutil.copyfile(workflow, copied_workflow)

            spec = {
                "max_parallel": 2,
                "tasks": [{"id": "only", "cmd": "true"}],
            }
            spec_path = isolated / "spec.json"
            write_json(spec_path, spec)

            p = run_workflow(
                ["run", str(spec_path)],
                cwd=isolated,
                script=copied_workflow,
            )
            record("default_report_run_exit_0", p.returncode == 0, proc_brief(p))
            default_report = isolated / "run-report.json"
            record(
                "default_report_file_created",
                default_report.is_file(),
                f"missing {default_report}",
            )
            if default_report.is_file():
                try:
                    d = json.loads(default_report.read_text(encoding="utf-8"))
                    record(
                        "default_report_content_success",
                        d.get("status") == "success"
                        and d.get("summary") == {"succeeded": 1, "failed": 0, "skipped": 0},
                        repr(d),
                    )
                except Exception as exc:
                    record("default_report_content_success", False, f"{exc}")

        guarded("default_report", test_default_report)

    passed = all(item["pass"] for item in CHECKS) and len(FAILURES) == 0
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
