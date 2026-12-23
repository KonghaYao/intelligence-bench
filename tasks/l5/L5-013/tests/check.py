import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


CHECKS = []
FAILURES = []
WORKSPACE = None
RUNNER = None
ENV = None


def record(name, passed, detail=""):
    passed = bool(passed)
    CHECKS.append({"name": name, "pass": passed})
    if not passed:
        FAILURES.append(f"{name}: {detail}" if detail else name)


def invoke(args, timeout=20):
    return subprocess.run(
        [sys.executable, str(RUNNER)] + [str(a) for a in args],
        cwd=str(WORKSPACE),
        env=ENV,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def write_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def read_json(path):
    raw = path.read_bytes()
    return raw, json.loads(raw.decode("utf-8"))


def keys_sorted_recursively(obj):
    if isinstance(obj, dict):
        keys = list(obj.keys())
        if keys != sorted(keys):
            return False
        return all(keys_sorted_recursively(v) for v in obj.values())
    if isinstance(obj, list):
        return all(keys_sorted_recursively(v) for v in obj)
    return True


def shell_redirection_with_var(directory, prefix, var_expression, suffix):
    prefix_path = str(directory).rstrip("/") + "/" + prefix
    prefix_word = shlex.quote(prefix_path)
    var_word = '"' + var_expression + '"'
    suffix_word = shlex.quote(suffix)
    return prefix_word + var_word + suffix_word


def marker_command(path, text="ran"):
    return f"printf '%s\\n' {shlex.quote(text)} > {shlex.quote(str(path))}"


def validate_common_report(rep):
    issues = []
    if not isinstance(rep, dict):
        return ["report is not an object"]
    for key in ("status", "waves", "jobs", "summary"):
        if key not in rep:
            issues.append(f"missing top-level key {key}")
    if issues:
        return issues

    if rep["status"] not in ("success", "failed"):
        issues.append(f"invalid report status {rep['status']!r}")

    if not isinstance(rep["waves"], list) or not all(
        isinstance(w, list) and all(isinstance(x, str) for x in w)
        for w in rep["waves"]
    ):
        issues.append("invalid waves")

    jobs = rep["jobs"]
    if not isinstance(jobs, dict):
        issues.append("jobs is not an object")
        return issues

    status_counts = {"success": 0, "failed": 0, "skipped": 0}
    for jid, info in jobs.items():
        if not isinstance(jid, str) or not isinstance(info, dict):
            issues.append(f"invalid job entry for {jid!r}")
            continue
        if "status" not in info or "exit_code" not in info:
            issues.append(f"job {jid} missing status/exit_code")
            continue
        st = info["status"]
        ec = info["exit_code"]
        if st not in status_counts:
            issues.append(f"job {jid} invalid status {st!r}")
            continue
        status_counts[st] += 1
        if st == "skipped":
            if ec is not None:
                issues.append(f"skipped job {jid} has non-null exit_code {ec!r}")
        else:
            if not isinstance(ec, int) or isinstance(ec, bool):
                issues.append(f"job {jid} has non-integer exit_code {ec!r}")
            elif st == "success" and ec != 0:
                issues.append(f"successful job {jid} has exit_code {ec}")
            elif st == "failed" and ec == 0:
                issues.append(f"failed job {jid} has exit_code 0")

    summary = rep["summary"]
    if not isinstance(summary, dict):
        issues.append("summary is not an object")
    else:
        for k, expected in (
            ("succeeded", status_counts["success"]),
            ("failed", status_counts["failed"]),
            ("skipped", status_counts["skipped"]),
        ):
            v = summary.get(k)
            if not isinstance(v, int) or isinstance(v, bool):
                issues.append(f"summary.{k} is not an integer: {v!r}")
            elif v != expected:
                issues.append(f"summary.{k}={v} but counted {expected}")

    if rep["status"] == "success" and (
        status_counts["failed"] != 0 or status_counts["skipped"] != 0
    ):
        issues.append("report status success but failed/skipped jobs exist")
    if rep["status"] == "failed" and (
        status_counts["failed"] == 0 and status_counts["skipped"] == 0
    ):
        issues.append("report status failed but no failed/skipped jobs exist")

    return issues


def parse_plan_result(res):
    if res.returncode != 0:
        return None, f"exit={res.returncode}, stderr={res.stderr!r}"
    try:
        obj = json.loads(res.stdout.strip())
    except Exception as exc:
        return None, f"stdout is not JSON: {exc}; stdout={res.stdout!r}"
    if not isinstance(obj, dict) or "waves" not in obj:
        return None, f"plan JSON missing waves: {obj!r}"
    return obj, ""


def invalid_config_case(tag, config_obj, base, raw_text=None):
    marker = base / f"{tag}_marker.txt"
    report = base / f"{tag}_report.json"

    if raw_text is not None:
        cfg = base / f"{tag}.json"
        cfg.write_text(raw_text, encoding="utf-8")
    else:
        cfg = base / f"{tag}.json"
        write_json(cfg, config_obj)

    plan_res = invoke(["plan", cfg])
    plan_ok = plan_res.returncode == 2
    plan_detail = f"plan exit={plan_res.returncode}, stdout={plan_res.stdout!r}, stderr={plan_res.stderr!r}"
    if plan_ok:
        try:
            plan_obj = json.loads(plan_res.stdout.strip())
            plan_ok = (
                isinstance(plan_obj, dict)
                and isinstance(plan_obj.get("error"), str)
                and len(plan_obj.get("error", "")) > 0
            )
            if not plan_ok:
                plan_detail = f"invalid error JSON: {plan_res.stdout!r}"
        except Exception as exc:
            plan_ok = False
            plan_detail = f"stdout not JSON: {exc}; stdout={plan_res.stdout!r}"
    record(f"invalid_{tag}_plan_exit2_and_error", plan_ok, plan_detail)

    run_res = invoke(["run", cfg, "--report", report])
    run_ok = (
        run_res.returncode == 2
        and not report.exists()
        and not marker.exists()
    )
    run_detail = (
        f"run exit={run_res.returncode}, report_exists={report.exists()}, "
        f"marker_exists={marker.exists()}, stdout={run_res.stdout!r}, stderr={run_res.stderr!r}"
    )
    record(f"invalid_{tag}_run_no_execution_no_report", run_ok, run_detail)


def test_basic_plan_run_and_reproducibility(tmp):
    base = tmp / "basic"
    base.mkdir()
    outdir = base / "envs"
    outdir.mkdir()
    cfg = base / "ci.json"
    report1 = base / "report1.json"
    report2 = base / "report2.json"

    redir = shell_redirection_with_var(
        outdir, "env_", "${MATRIX_PY}", ".txt"
    )
    test_cmd = (
        "printf 'MATRIX_PY=%s\\nCI_JOB_ID=%s\\n' "
        f'"$MATRIX_PY" "$CI_JOB_ID" > {redir}'
    )

    config = {
        "max_parallel": 2,
        "jobs": {
            "lint": {"cmd": "true"},
            "test": {
                "cmd": test_cmd,
                "needs": ["lint"],
                "matrix": {"py": ["3.10", "3.11"]},
            },
            "package": {"cmd": "true", "needs": ["test"]},
            "docs": {"cmd": "true"},
        },
    }
    write_json(cfg, config)

    expected_waves = [
        ["docs", "lint"],
        ["test[py=3.10]", "test[py=3.11]"],
        ["package"],
    ]

    plan_res = invoke(["plan", cfg])
    plan_obj, plan_err = parse_plan_result(plan_res)
    plan_ok = plan_obj is not None and plan_obj.get("waves") == expected_waves
    record(
        "acceptance1_plan_waves",
        plan_ok,
        plan_err or f"waves={plan_obj.get('waves') if plan_obj else None!r}",
    )
    record(
        "plan_does_not_execute_commands",
        not any(outdir.iterdir()),
        f"unexpected files after plan: {[p.name for p in outdir.iterdir()]}",
    )

    run_res = invoke(["run", cfg, "--report", report1])
    run_ok = run_res.returncode == 0 and report1.exists()
    record(
        "basic_run_exit0_and_report_written",
        run_ok,
        f"exit={run_res.returncode}, report_exists={report1.exists()}, stderr={run_res.stderr!r}",
    )

    if report1.exists():
        raw1, report_data = read_json(report1)
        issues = validate_common_report(report_data)
        if report_data.get("waves") != expected_waves:
            issues.append(f"report waves mismatch: {report_data.get('waves')!r}")
        expected_ids = {
            "docs",
            "lint",
            "test[py=3.10]",
            "test[py=3.11]",
            "package",
        }
        if set(report_data.get("jobs", {}).keys()) != expected_ids:
            issues.append(f"report job ids mismatch: {list(report_data.get('jobs', {}).keys())!r}")
        for jid in expected_ids:
            info = report_data.get("jobs", {}).get(jid)
            if not isinstance(info, dict) or info.get("status") != "success" or info.get("exit_code") != 0:
                issues.append(f"job {jid} not success/0: {info!r}")
        if report_data.get("status") != "success":
            issues.append(f"status={report_data.get('status')!r}")
        if report_data.get("summary") != {"failed": 0, "succeeded": 5, "skipped": 0}:
            issues.append(f"summary={report_data.get('summary')!r}")
        if not keys_sorted_recursively(report_data):
            issues.append("JSON object keys are not lexicographically sorted")
        record("basic_report_contract_and_sorting", not issues, "; ".join(issues))

        f310 = outdir / "env_3.10.txt"
        f311 = outdir / "env_3.11.txt"
        env_ok = f310.exists() and f311.exists()
        detail = ""
        if env_ok:
            lines310 = f310.read_text(encoding="utf-8").splitlines()
            lines311 = f311.read_text(encoding="utf-8").splitlines()
            exp310 = ["MATRIX_PY=3.10", "CI_JOB_ID=test[py=3.10]"]
            exp311 = ["MATRIX_PY=3.11", "CI_JOB_ID=test[py=3.11]"]
            env_ok = lines310 == exp310 and lines311 == exp311
            detail = f"3.10={lines310!r}, 3.11={lines311!r}"
        else:
            detail = f"files={[p.name for p in outdir.iterdir()]!r}"
        record("acceptance2_matrix_env_and_ci_job_id", env_ok, detail)

        run2_res = invoke(["run", cfg, "--report", report2])
        plan2_res = invoke(["plan", cfg])
        reproducible = (
            run2_res.returncode == 0
            and report2.exists()
            and report2.read_bytes() == raw1
            and plan2_res.returncode == 0
            and plan2_res.stdout == plan_res.stdout
        )
        record(
            "repeated_run_report_and_plan_bytes_identical",
            reproducible,
            f"run2_exit={run2_res.returncode}, report2_exists={report2.exists()}, "
            f"report_equal={report2.exists() and report2.read_bytes() == raw1}, "
            f"plan_stdout_equal={plan2_res.stdout == plan_res.stdout}",
        )


def test_invalid_configs(tmp):
    base = tmp / "invalid"
    base.mkdir()

    m_unknown = base / "unknown_marker.txt"
    unknown = {
        "max_parallel": 2,
        "jobs": {
            "independent": {"cmd": marker_command(m_unknown)},
            "bad": {"cmd": "true", "needs": ["missing"]},
        },
    }
    invalid_config_case("unknown_need", unknown, base)

    m_cycle = base / "cycle_marker.txt"
    cycle = {
        "max_parallel": 2,
        "jobs": {
            "independent": {"cmd": marker_command(m_cycle)},
            "a": {"cmd": "true", "needs": ["b"]},
            "b": {"cmd": "true", "needs": ["a"]},
        },
    }
    invalid_config_case("dependency_cycle", cycle, base)

    m_empty = base / "empty_marker.txt"
    empty_matrix = {
        "max_parallel": 2,
        "jobs": {
            "independent": {"cmd": marker_command(m_empty)},
            "bad": {"cmd": "true", "matrix": {"py": []}},
        },
    }
    invalid_config_case("empty_matrix", empty_matrix, base)

    m_dup = base / "dup_marker.txt"
    duplicate_matrix = {
        "max_parallel": 2,
        "jobs": {
            "independent": {"cmd": marker_command(m_dup)},
            "bad": {"cmd": "true", "matrix": {"py": ["3.10", "3.10"]}},
        },
    }
    invalid_config_case("duplicate_matrix_value", duplicate_matrix, base)

    m_missing = base / "missing_cmd_marker.txt"
    missing_cmd = {
        "max_parallel": 2,
        "jobs": {
            "independent": {"cmd": marker_command(m_missing)},
            "bad": {"needs": []},
        },
    }
    invalid_config_case("missing_cmd", missing_cmd, base)

    malformed_cfg = base / "malformed.json"
    malformed_cfg.write_text("{not valid json", encoding="utf-8")
    malformed_report = base / "malformed_report.json"
    p = invoke(["plan", malformed_cfg])
    malformed_plan_ok = p.returncode == 2
    malformed_detail = f"exit={p.returncode}, stdout={p.stdout!r}, stderr={p.stderr!r}"
    if malformed_plan_ok:
        try:
            obj = json.loads(p.stdout.strip())
            malformed_plan_ok = isinstance(obj, dict) and isinstance(obj.get("error"), str) and bool(obj["error"])
        except Exception as exc:
            malformed_plan_ok = False
            malformed_detail = f"stdout not JSON: {exc}; stdout={p.stdout!r}"
    record("invalid_malformed_json_plan_exit2_and_error", malformed_plan_ok, malformed_detail)
    r = invoke(["run", malformed_cfg, "--report", malformed_report])
    record(
        "invalid_malformed_json_run_exit2_no_report",
        r.returncode == 2 and not malformed_report.exists(),
        f"exit={r.returncode}, report_exists={malformed_report.exists()}",
    )


def test_failure_propagation(tmp):
    base = tmp / "failure"
    base.mkdir()
    cfg = base / "ci.json"
    report = base / "report.json"
    test_marker = base / "test_runs.txt"
    package_marker = base / "package_runs.txt"
    docs_marker = base / "docs_runs.txt"

    test_cmd = (
        f'if [ "$MATRIX_PY" = "3.11" ]; then '
        f"printf '%s\\n' \"$CI_JOB_ID\" >> {shlex.quote(str(test_marker))}; "
        f"exit 7; "
        f'else printf \'%s\\n\' "$CI_JOB_ID" >> {shlex.quote(str(test_marker))}; '
        f"exit 0; fi"
    )
    package_cmd = marker_command(package_marker, "package-ran")
    docs_cmd = marker_command(docs_marker, "docs-ran")

    config = {
        "max_parallel": 2,
        "jobs": {
            "lint": {"cmd": "true"},
            "test": {
                "cmd": test_cmd,
                "needs": ["lint"],
                "matrix": {"py": ["3.10", "3.11"]},
            },
            "package": {"cmd": package_cmd, "needs": ["test"]},
            "docs": {"cmd": docs_cmd},
        },
    }
    write_json(cfg, config)

    res = invoke(["run", cfg, "--report", report])
    issues = []
    if res.returncode != 1:
        issues.append(f"run exit={res.returncode}, expected 1")
    if not report.exists():
        issues.append("report not written")
        record("acceptance4_failure_propagation", False, "; ".join(issues))
        return

    _, rep = read_json(report)
    issues.extend(validate_common_report(rep))

    expected_waves = [
        ["docs", "lint"],
        ["test[py=3.10]", "test[py=3.11]"],
        ["package"],
    ]
    if rep.get("waves") != expected_waves:
        issues.append(f"waves={rep.get('waves')!r}")
    if rep.get("status") != "failed":
        issues.append(f"status={rep.get('status')!r}")

    jobs = rep.get("jobs", {})
    expected_jobs = {
        "docs": ("success", 0),
        "lint": ("success", 0),
        "test[py=3.10]": ("success", 0),
        "test[py=3.11]": ("failed", 7),
        "package": ("skipped", None),
    }
    for jid, (st, ec) in expected_jobs.items():
        info = jobs.get(jid)
        if not isinstance(info, dict) or info.get("status") != st or info.get("exit_code") != ec:
            issues.append(f"{jid}: got {info!r}, expected status={st}, exit_code={ec}")
    if rep.get("summary") != {"failed": 1, "succeeded": 3, "skipped": 1}:
        issues.append(f"summary={rep.get('summary')!r}")

    if not test_marker.exists():
        issues.append("matrix test marker missing")
    else:
        lines = set(test_marker.read_text(encoding="utf-8").splitlines())
        if lines != {"test[py=3.10]", "test[py=3.11]"}:
            issues.append(f"matrix test marker lines={lines!r}")
    if package_marker.exists():
        issues.append("package command executed despite failed dependency")
    if not docs_marker.exists():
        issues.append("independent docs branch did not execute")

    record("acceptance4_failure_propagation", not issues, "; ".join(issues))


def test_transitive_skipping(tmp):
    base = tmp / "transitive"
    base.mkdir()
    cfg = base / "ci.json"
    report = base / "report.json"
    mid_marker = base / "mid.txt"
    leaf_marker = base / "leaf.txt"

    config = {
        "max_parallel": 2,
        "jobs": {
            "root": {"cmd": "exit 3"},
            "mid": {"cmd": marker_command(mid_marker), "needs": ["root"]},
            "leaf": {"cmd": marker_command(leaf_marker), "needs": ["mid"]},
            "independent": {"cmd": "true"},
        },
    }
    write_json(cfg, config)
    res = invoke(["run", cfg, "--report", report])

    issues = []
    if res.returncode != 1:
        issues.append(f"exit={res.returncode}")
    if not report.exists():
        issues.append("report missing")
    else:
        _, rep = read_json(report)
        issues.extend(validate_common_report(rep))
        jobs = rep.get("jobs", {})
        if jobs.get("root", {}).get("status") != "failed":
            issues.append(f"root={jobs.get('root')!r}")
        if jobs.get("mid", {}).get("status") != "skipped" or jobs.get("mid", {}).get("exit_code") is not None:
            issues.append(f"mid={jobs.get('mid')!r}")
        if jobs.get("leaf", {}).get("status") != "skipped" or jobs.get("leaf", {}).get("exit_code") is not None:
            issues.append(f"leaf={jobs.get('leaf')!r}")
        if jobs.get("independent", {}).get("status") != "success":
            issues.append(f"independent={jobs.get('independent')!r}")
        if rep.get("summary") != {"failed": 1, "succeeded": 1, "skipped": 2}:
            issues.append(f"summary={rep.get('summary')!r}")
    if mid_marker.exists():
        issues.append("mid command executed")
    if leaf_marker.exists():
        issues.append("leaf command executed")
    record("transitive_dependency_skip", not issues, "; ".join(issues))


def test_fail_fast(tmp):
    base = tmp / "failfast"
    base.mkdir()
    cfg = base / "ci.json"
    report_ff = base / "ff_report.json"
    report_normal = base / "normal_report.json"
    b_marker = base / "b_marker.txt"

    config = {
        "max_parallel": 1,
        "jobs": {
            "b": {
                "cmd": f"sleep 0.2; printf 'b\\n' > {shlex.quote(str(b_marker))}",
            },
            "a": {"cmd": "exit 5"},
        },
    }
    write_json(cfg, config)

    plan_res = invoke(["plan", cfg])
    plan_obj, plan_err = parse_plan_result(plan_res)
    record(
        "fail_fast_wave_sorted_before_execution",
        plan_obj is not None and plan_obj.get("waves") == [["a", "b"]],
        plan_err or f"waves={plan_obj.get('waves') if plan_obj else None!r}",
    )

    ff_res = invoke(["run", cfg, "--report", report_ff, "--fail-fast"])
    ff_issues = []
    if ff_res.returncode != 1:
        ff_issues.append(f"exit={ff_res.returncode}")
    if not report_ff.exists():
        ff_issues.append("report missing")
    else:
        _, rep = read_json(report_ff)
        ff_issues.extend(validate_common_report(rep))
        jobs = rep.get("jobs", {})
        if jobs.get("a") != {"exit_code": 5, "status": "failed"} and not (
            jobs.get("a", {}).get("status") == "failed"
            and jobs.get("a", {}).get("exit_code") == 5
        ):
            ff_issues.append(f"a={jobs.get('a')!r}")
        if not (
            jobs.get("b", {}).get("status") == "skipped"
            and jobs.get("b", {}).get("exit_code") is None
        ):
            ff_issues.append(f"b={jobs.get('b')!r}")
        if rep.get("summary") != {"failed": 1, "succeeded": 0, "skipped": 1}:
            ff_issues.append(f"summary={rep.get('summary')!r}")
    if b_marker.exists():
        ff_issues.append("b marker exists after fail-fast")
    record("acceptance5_fail_fast_skips_unstarted", not ff_issues, "; ".join(ff_issues))

    normal_res = invoke(["run", cfg, "--report", report_normal])
    normal_issues = []
    if normal_res.returncode != 1:
        normal_issues.append(f"exit={normal_res.returncode}")
    if not b_marker.exists():
        normal_issues.append("b marker missing without fail-fast")
    if not report_normal.exists():
        normal_issues.append("report missing")
    else:
        _, rep = read_json(report_normal)
        normal_issues.extend(validate_common_report(rep))
        jobs = rep.get("jobs", {})
        if jobs.get("a", {}).get("status") != "failed":
            normal_issues.append(f"a={jobs.get('a')!r}")
        if jobs.get("b", {}).get("status") != "success" or jobs.get("b", {}).get("exit_code") != 0:
            normal_issues.append(f"b={jobs.get('b')!r}")
        if rep.get("summary") != {"failed": 1, "succeeded": 1, "skipped": 0}:
            normal_issues.append(f"summary={rep.get('summary')!r}")
    record("acceptance5_without_fail_fast_runs_b", not normal_issues, "; ".join(normal_issues))


def test_fail_fast_allows_started_tasks(tmp):
    base = tmp / "failfast_started"
    base.mkdir()
    cfg = base / "ci.json"
    report = base / "report.json"
    b_marker = base / "b_finished.txt"

    config = {
        "max_parallel": 2,
        "jobs": {
            "a": {"cmd": "sleep 0.15; exit 4"},
            "b": {
                "cmd": f"sleep 0.30; printf 'finished\\n' > {shlex.quote(str(b_marker))}",
            },
        },
    }
    write_json(cfg, config)
    res = invoke(["run", cfg, "--report", report, "--fail-fast"], timeout=20)

    issues = []
    if res.returncode != 1:
        issues.append(f"exit={res.returncode}")
    if not b_marker.exists():
        issues.append("already-started b did not finish")
    if not report.exists():
        issues.append("report missing")
    else:
        _, rep = read_json(report)
        issues.extend(validate_common_report(rep))
        jobs = rep.get("jobs", {})
        if jobs.get("a", {}).get("status") != "failed" or jobs.get("a", {}).get("exit_code") != 4:
            issues.append(f"a={jobs.get('a')!r}")
        if jobs.get("b", {}).get("status") != "success" or jobs.get("b", {}).get("exit_code") != 0:
            issues.append(f"b={jobs.get('b')!r}")
        if rep.get("summary") != {"failed": 1, "succeeded": 1, "skipped": 0}:
            issues.append(f"summary={rep.get('summary')!r}")
    record("fail_fast_allows_already_started_to_complete", not issues, "; ".join(issues))


def test_parallelism(tmp):
    base = tmp / "parallel"
    base.mkdir()
    cfg = base / "ci.json"
    report_parallel = base / "parallel_report.json"
    report_serial = base / "serial_report.json"

    config = {
        "max_parallel": 2,
        "jobs": {
            "j1": {"cmd": "sleep 0.3"},
            "j2": {"cmd": "sleep 0.3"},
        },
    }
    write_json(cfg, config)

    t0 = time.perf_counter()
    res_p = invoke(["run", cfg, "--report", report_parallel], timeout=20)
    elapsed_p = time.perf_counter() - t0

    t1 = time.perf_counter()
    res_s = invoke(["run", cfg, "--report", report_serial, "--max-parallel", "1"], timeout=20)
    elapsed_s = time.perf_counter() - t1

    parallel_ok = (
        res_p.returncode == 0
        and report_parallel.exists()
        and elapsed_p < 0.55
    )
    record(
        "acceptance6_parallel_under_0_55s",
        parallel_ok,
        f"exit={res_p.returncode}, elapsed={elapsed_p:.4f}s",
    )

    serial_ok = (
        res_s.returncode == 0
        and report_serial.exists()
        and elapsed_s >= 0.6
    )
    record(
        "acceptance6_max_parallel_override_1_at_least_0_6s",
        serial_ok,
        f"exit={res_s.returncode}, elapsed={elapsed_s:.4f}s",
    )


def test_multidimensional_matrix(tmp):
    base = tmp / "multidim"
    base.mkdir()
    outdir = base / "envs"
    outdir.mkdir()
    cfg = base / "ci.json"
    report = base / "report.json"

    redir = shell_redirection_with_var(
        outdir, "", "${MATRIX_A}_${MATRIX_Z}", ".txt"
    )
    build_cmd = (
        "printf 'A=%s Z=%s ID=%s\\n' "
        f'"$MATRIX_A" "$MATRIX_Z" "$CI_JOB_ID" > {redir}'
    )

    config = {
        "max_parallel": 2,
        "jobs": {
            "build": {
                "cmd": build_cmd,
                "matrix": {
                    "z": ["2", "1"],
                    "a": ["x", "y"],
                },
            },
            "deploy": {"cmd": "true", "needs": ["build"]},
            "early": {"cmd": "true"},
        },
    }
    write_json(cfg, config)

    expected_builds = [
        "build[a=x,z=1]",
        "build[a=x,z=2]",
        "build[a=y,z=1]",
        "build[a=y,z=2]",
    ]
    expected_waves = [
        expected_builds + ["early"],
        ["deploy"],
    ]

    plan_res = invoke(["plan", cfg])
    plan_obj, plan_err = parse_plan_result(plan_res)
    record(
        "multidim_matrix_expansion_and_sorted_waves",
        plan_obj is not None and plan_obj.get("waves") == expected_waves,
        plan_err or f"waves={plan_obj.get('waves') if plan_obj else None!r}",
    )

    run_res = invoke(["run", cfg, "--report", report])
    issues = []
    if run_res.returncode != 0:
        issues.append(f"exit={run_res.returncode}")
    if not report.exists():
        issues.append("report missing")
    else:
        _, rep = read_json(report)
        issues.extend(validate_common_report(rep))
        if rep.get("waves") != expected_waves:
            issues.append(f"waves={rep.get('waves')!r}")
        if set(rep.get("jobs", {}).keys()) != set(expected_builds + ["early", "deploy"]):
            issues.append(f"job keys={list(rep.get('jobs', {}).keys())!r}")
        if rep.get("summary") != {"failed": 0, "succeeded": 6, "skipped": 0}:
            issues.append(f"summary={rep.get('summary')!r}")

    expected_files = {
        "x_1.txt": "A=x Z=1 ID=build[a=x,z=1]",
        "x_2.txt": "A=x Z=2 ID=build[a=x,z=2]",
        "y_1.txt": "A=y Z=1 ID=build[a=y,z=1]",
        "y_2.txt": "A=y Z=2 ID=build[a=y,z=2]",
    }
    for name, expected in expected_files.items():
        p = outdir / name
        if not p.exists():
            issues.append(f"missing {name}")
        else:
            got = p.read_text(encoding="utf-8").strip()
            if got != expected:
                issues.append(f"{name}: got {got!r}, expected {expected!r}")

    record("multidim_matrix_env_execution", not issues, "; ".join(issues))


def main():
    global WORKSPACE, RUNNER, ENV

    if len(sys.argv) != 2:
        print(json.dumps(
            {
                "pass": False,
                "checks": [{"name": "cli_usage", "pass": False}],
                "failures": ["usage: python3 check.py <workspace_dir>"],
            },
            ensure_ascii=False,
        ))
        return 1

    WORKSPACE = Path(sys.argv[1]).resolve()
    RUNNER = WORKSPACE / "ci_runner.py"

    if not WORKSPACE.is_dir():
        record("workspace_directory_exists", False, str(WORKSPACE))
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        return 1

    if not RUNNER.is_file():
        record("ci_runner_py_exists", False, str(RUNNER))
        print(json.dumps({"pass": False, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
        return 1

    record("ci_runner_py_exists", True)

    env = os.environ.copy()
    old_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(WORKSPACE) + (
        os.pathsep + old_pythonpath if old_pythonpath else ""
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    ENV = env

    temp_ctx = tempfile.TemporaryDirectory(prefix="ci_runner_check_")
    tmp = Path(temp_ctx.name)
    try:
        tests = [
            ("test_basic_plan_run_and_reproducibility", test_basic_plan_run_and_reproducibility),
            ("test_invalid_configs", test_invalid_configs),
            ("test_failure_propagation", test_failure_propagation),
            ("test_transitive_skipping", test_transitive_skipping),
            ("test_fail_fast", test_fail_fast),
            ("test_fail_fast_allows_started_tasks", test_fail_fast_allows_started_tasks),
            ("test_parallelism", test_parallelism),
            ("test_multidimensional_matrix", test_multidimensional_matrix),
        ]
        for name, fn in tests:
            try:
                sub = tmp / name
                sub.mkdir(exist_ok=True)
                fn(sub)
            except subprocess.TimeoutExpired as exc:
                record(name + "_no_timeout", False, f"timeout: {exc}")
            except Exception as exc:
                record(name + "_no_exception", False, repr(exc))
    finally:
        try:
            temp_ctx.cleanup()
        except Exception:
            pass

    all_pass = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {
        "pass": all_pass,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if all_pass else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        fallback = {
            "pass": False,
            "checks": CHECKS + [{"name": "uncaught_checker_exception", "pass": False}],
            "failures": FAILURES + [f"uncaught_checker_exception: {exc!r}"],
        }
        print(json.dumps(fallback, ensure_ascii=False))
        sys.exit(1)
