#!/usr/bin/env python3
import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


class Harness:
    def __init__(self):
        self.checks = []
        self.failures = []

    def run_check(self, name, func):
        try:
            func()
            self.checks.append({"name": name, "pass": True})
        except Exception as exc:
            msg = f"{name}: {type(exc).__name__}: {exc}"
            self.checks.append({"name": name, "pass": False})
            self.failures.append(msg)

    def fail_now(self, name, message):
        self.checks.append({"name": name, "pass": False})
        self.failures.append(f"{name}: {message}")

    def report(self):
        return {
            "pass": len(self.failures) == 0,
            "checks": self.checks,
            "failures": self.failures,
        }


def assert_true(cond, msg):
    if not cond:
        raise AssertionError(msg)


def assert_eq(actual, expected, msg):
    if actual != expected:
        raise AssertionError(f"{msg}: expected {expected!r}, got {actual!r}")


def is_json_int(value):
    return type(value) is int


def decode_stdout(proc):
    try:
        text = proc.stdout.decode("utf-8")
    except Exception as exc:
        raise AssertionError(f"stdout is not valid UTF-8: {exc}") from exc
    try:
        return json.loads(text)
    except Exception as exc:
        raise AssertionError(f"stdout is not valid JSON ({exc}); stdout={text!r}") from exc


def main():
    h = Harness()

    if len(sys.argv) < 2:
        h.fail_now("command_line", "workspace_dir argument is required")
        print(json.dumps(h.report(), ensure_ascii=False))
        return 1

    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        h.fail_now("workspace_directory", f"not a directory: {workspace}")
        print(json.dumps(h.report(), ensure_ascii=False))
        return 1

    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    def run_cli(args, timeout=20):
        cmd = [sys.executable, "-m", "scheduler"] + list(args)
        return subprocess.run(
            cmd,
            cwd=str(workspace),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )

    def safe_run_cli(args):
        try:
            return run_cli(args), None
        except Exception as exc:
            return None, exc

    with tempfile.TemporaryDirectory(prefix="scheduler_check_") as tmp:
        tmpdir = Path(tmp)

        def write_json_file(name, obj):
            path = tmpdir / name
            with open(path, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False)
            return str(path)

        def write_text_file(name, text):
            path = tmpdir / name
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            return str(path)

        jobs1 = {
            "parallelism": 2,
            "jobs": [
                {"id": "a", "deps": [], "duration": 3},
                {"id": "b", "deps": ["a"], "duration": 2},
                {"id": "c", "deps": [], "duration": 4},
            ],
        }
        jobs1_permuted = {
            "parallelism": 2,
            "jobs": [
                {"id": "c", "deps": [], "duration": 4},
                {"id": "a", "deps": [], "duration": 3},
                {"id": "b", "deps": ["a"], "duration": 2},
            ],
        }
        jobs2 = {
            "parallelism": 1,
            "jobs": [
                {"id": "a", "deps": [], "duration": 2},
                {"id": "b", "deps": [], "duration": 2},
                {"id": "c", "deps": ["a"], "duration": 3},
                {"id": "d", "deps": ["b"], "duration": 1},
            ],
        }
        jobs_dep_only = {
            "parallelism": 2,
            "jobs": [
                {"id": "a", "deps": [], "duration": 3},
                {"id": "b", "deps": ["a"], "duration": 2},
            ],
        }

        jobs1_path = write_json_file("jobs1.json", jobs1)
        jobs1_permuted_path = write_json_file("jobs1_permuted.json", jobs1_permuted)
        jobs2_path = write_json_file("jobs2.json", jobs2)
        jobs_dep_path = write_json_file("jobs_dep_only.json", jobs_dep_only)

        case1_proc, case1_exc = safe_run_cli(["plan", jobs1_path])
        case2_proc, case2_exc = safe_run_cli(["plan", jobs2_path])

        case1_obj = None
        case2_obj = None
        if case1_proc is not None:
            try:
                case1_obj = decode_stdout(case1_proc)
            except Exception:
                case1_obj = None
        if case2_proc is not None:
            try:
                case2_obj = decode_stdout(case2_proc)
            except Exception:
                case2_obj = None

        def check_plan_shape_and_values(obj, expected_schedule, makespan, critical_path, label):
            assert_true(isinstance(obj, dict), f"{label}: output must be a JSON object")
            for key in ("schedule", "makespan", "critical_path", "verified"):
                assert_true(key in obj, f"{label}: missing key {key!r}")
            assert_true(isinstance(obj["schedule"], list), f"{label}: schedule must be a list")
            assert_true(is_json_int(obj["makespan"]), f"{label}: makespan must be an integer")
            assert_true(is_json_int(obj["critical_path"]), f"{label}: critical_path must be an integer")
            assert_true(obj["verified"] is True, f"{label}: verified must be true")
            assert_eq(obj["makespan"], makespan, f"{label}: makespan")
            assert_eq(obj["critical_path"], critical_path, f"{label}: critical_path")

            actual_compact = []
            for item in obj["schedule"]:
                assert_true(isinstance(item, dict), f"{label}: schedule entry must be object")
                assert_true(isinstance(item.get("id"), str), f"{label}: schedule id must be string")
                assert_true(is_json_int(item.get("start")), f"{label}: start must be integer")
                assert_true(is_json_int(item.get("finish")), f"{label}: finish must be integer")
                actual_compact.append([item["id"], item["start"], item["finish"]])
            expected_compact = [[x["id"], x["start"], x["finish"]] for x in expected_schedule]
            assert_eq(actual_compact, expected_compact, f"{label}: schedule entries")
            ids = [item["id"] for item in obj["schedule"]]
            assert_eq(ids, sorted(ids), f"{label}: schedule must be sorted by id")

        def check_case1():
            assert_true(case1_exc is None, f"failed to execute scheduler: {case1_exc}")
            assert_true(case1_proc is not None, "no process result")
            assert_eq(case1_proc.returncode, 0, "plan case 1 exit code")
            check_plan_shape_and_values(
                case1_obj,
                [
                    {"id": "a", "start": 0, "finish": 3},
                    {"id": "b", "start": 3, "finish": 5},
                    {"id": "c", "start": 0, "finish": 4},
                ],
                5,
                5,
                "case1",
            )

        h.run_check("plan_case1_exact_values", check_case1)

        def check_case2():
            assert_true(case2_exc is None, f"failed to execute scheduler: {case2_exc}")
            assert_true(case2_proc is not None, "no process result")
            assert_eq(case2_proc.returncode, 0, "plan case 2 exit code")
            check_plan_shape_and_values(
                case2_obj,
                [
                    {"id": "a", "start": 0, "finish": 2},
                    {"id": "b", "start": 2, "finish": 4},
                    {"id": "c", "start": 4, "finish": 7},
                    {"id": "d", "start": 7, "finish": 8},
                ],
                8,
                5,
                "case2",
            )

        h.run_check("plan_case2_exact_values", check_case2)

        def check_repeat_bytes_identical():
            p1, e1 = safe_run_cli(["plan", jobs1_path])
            p2, e2 = safe_run_cli(["plan", jobs1_path])
            assert_true(e1 is None and e2 is None, f"execution error: {e1 or e2}")
            assert_eq(p1.returncode, 0, "first repeated run exit code")
            assert_eq(p2.returncode, 0, "second repeated run exit code")
            assert_true(
                p1.stdout == p2.stdout,
                "repeated plan runs must produce byte-identical stdout",
            )

        h.run_check("plan_repeat_byte_identical", check_repeat_bytes_identical)

        def check_input_order_independent():
            assert_true(case1_proc is not None, "case1 process missing")
            assert_eq(case1_proc.returncode, 0, "case1 exit code")
            p, exc = safe_run_cli(["plan", jobs1_permuted_path])
            assert_true(exc is None, f"execution error: {exc}")
            assert_eq(p.returncode, 0, "permuted input exit code")
            assert_true(
                p.stdout == case1_proc.stdout,
                "permuting jobs array must not change deterministic plan output",
            )

        h.run_check("plan_deterministic_to_input_order", check_input_order_independent)

        def expect_plan_invalid(config_obj, filename):
            path = write_json_file(filename, config_obj)
            p, exc = safe_run_cli(["plan", path])
            assert_true(exc is None, f"execution error: {exc}")
            assert_eq(p.returncode, 2, "invalid config exit code")
            obj = decode_stdout(p)
            assert_true(isinstance(obj, dict), "invalid plan output must be JSON object")
            assert_true(
                isinstance(obj.get("error"), str) and obj["error"].strip(),
                "invalid plan output must contain non-empty string error",
            )

        basic_invalid_configs = [
            (
                "unknown_dep",
                {"parallelism": 1, "jobs": [{"id": "a", "deps": ["missing"], "duration": 1}]},
            ),
            (
                "self_dep",
                {"parallelism": 1, "jobs": [{"id": "a", "deps": ["a"], "duration": 1}]},
            ),
            (
                "cycle",
                {
                    "parallelism": 1,
                    "jobs": [
                        {"id": "a", "deps": ["b"], "duration": 1},
                        {"id": "b", "deps": ["a"], "duration": 1},
                    ],
                },
            ),
            (
                "duration_zero",
                {"parallelism": 1, "jobs": [{"id": "a", "deps": [], "duration": 0}]},
            ),
        ]

        for label, cfg in basic_invalid_configs:
            def make_check(c=cfg, n=f"invalid_{label}.json"):
                def _check():
                    expect_plan_invalid(c, n)
                return _check
            h.run_check(f"plan_invalid_{label}", make_check())

        extra_invalid_configs = [
            (
                "duplicate_id",
                {
                    "parallelism": 1,
                    "jobs": [
                        {"id": "a", "deps": [], "duration": 1},
                        {"id": "a", "deps": [], "duration": 2},
                    ],
                },
            ),
            (
                "empty_id",
                {"parallelism": 1, "jobs": [{"id": "", "deps": [], "duration": 1}]},
            ),
            (
                "non_string_id",
                {"parallelism": 1, "jobs": [{"id": 1, "deps": [], "duration": 1}]},
            ),
            (
                "parallelism_zero",
                {"parallelism": 0, "jobs": [{"id": "a", "deps": [], "duration": 1}]},
            ),
            (
                "parallelism_negative",
                {"parallelism": -1, "jobs": [{"id": "a", "deps": [], "duration": 1}]},
            ),
            (
                "parallelism_float",
                {"parallelism": 1.5, "jobs": [{"id": "a", "deps": [], "duration": 1}]},
            ),
            (
                "parallelism_bool",
                {"parallelism": True, "jobs": [{"id": "a", "deps": [], "duration": 1}]},
            ),
            (
                "duration_negative",
                {"parallelism": 1, "jobs": [{"id": "a", "deps": [], "duration": -1}]},
            ),
            (
                "duration_float",
                {"parallelism": 1, "jobs": [{"id": "a", "deps": [], "duration": 1.5}]},
            ),
            (
                "duration_bool",
                {"parallelism": 1, "jobs": [{"id": "a", "deps": [], "duration": True}]},
            ),
            (
                "deps_wrong_type",
                {"parallelism": 1, "jobs": [{"id": "a", "deps": "x", "duration": 1}]},
            ),
            (
                "missing_duration",
                {"parallelism": 1, "jobs": [{"id": "a", "deps": []}]},
            ),
            (
                "jobs_not_list",
                {"parallelism": 1, "jobs": {}},
            ),
        ]

        for idx, (label, cfg) in enumerate(extra_invalid_configs):
            def make_extra_check(c=cfg, i=idx, name=label):
                def _check():
                    expect_plan_invalid(c, f"extra_invalid_{i}_{name}.json")
                return _check
            h.run_check(f"plan_invalid_schema_{label}", make_extra_check())

        def check_plan_malformed_json():
            path = write_text_file("malformed_jobs.json", "{not valid json")
            p, exc = safe_run_cli(["plan", path])
            assert_true(exc is None, f"execution error: {exc}")
            assert_eq(p.returncode, 2, "malformed JSON plan exit code")
            obj = decode_stdout(p)
            assert_true(isinstance(obj, dict), "malformed JSON output must be object")
            assert_true(
                isinstance(obj.get("error"), str) and obj["error"].strip(),
                "malformed JSON must produce non-empty error",
            )

        h.run_check("plan_invalid_malformed_json", check_plan_malformed_json)

        def verify_semantic_invalid(jobs_path, schedule_obj, filename):
            schedule_path = write_json_file(filename, schedule_obj)
            p, exc = safe_run_cli(["verify", jobs_path, schedule_path])
            assert_true(exc is None, f"execution error: {exc}")
            assert_eq(p.returncode, 1, "semantic schedule violation exit code")
            obj = decode_stdout(p)
            assert_true(isinstance(obj, dict), "verify output must be JSON object")
            assert_true(obj.get("valid") is False, "verify valid must be false")
            errors = obj.get("errors")
            assert_true(isinstance(errors, list), "verify errors must be a list")
            assert_true(len(errors) > 0, "verify errors must be non-empty on violation")
            return errors

        def check_verify_valid_case1():
            assert_true(case1_obj is not None, "case1 plan JSON unavailable")
            schedule_path = write_json_file("case1_schedule.json", case1_obj)
            p, exc = safe_run_cli(["verify", jobs1_path, schedule_path])
            assert_true(exc is None, f"execution error: {exc}")
            assert_eq(p.returncode, 0, "verify case1 valid exit code")
            obj = decode_stdout(p)
            assert_true(obj.get("valid") is True, "verify case1 valid must be true")
            assert_eq(obj.get("errors"), [], "verify case1 errors")

        h.run_check("verify_valid_case1", check_verify_valid_case1)

        def check_verify_valid_case2():
            assert_true(case2_obj is not None, "case2 plan JSON unavailable")
            schedule_path = write_json_file("case2_schedule.json", case2_obj)
            p, exc = safe_run_cli(["verify", jobs2_path, schedule_path])
            assert_true(exc is None, f"execution error: {exc}")
            assert_eq(p.returncode, 0, "verify case2 valid exit code")
            obj = decode_stdout(p)
            assert_true(obj.get("valid") is True, "verify case2 valid must be true")
            assert_eq(obj.get("errors"), [], "verify case2 errors")

        h.run_check("verify_valid_case2", check_verify_valid_case2)

        def get_case1_schedule_copy():
            assert_true(
                isinstance(case1_obj, dict) and isinstance(case1_obj.get("schedule"), list),
                "case1 plan output unavailable",
            )
            return copy.deepcopy(case1_obj)

        def find_entry(schedule_obj, task_id):
            for item in schedule_obj["schedule"]:
                if item.get("id") == task_id:
                    return item
            raise AssertionError(f"task {task_id!r} not found in schedule fixture")

        def check_tamper_dependency_acceptance():
            obj = get_case1_schedule_copy()
            find_entry(obj, "b")["start"] = 2
            verify_semantic_invalid(jobs1_path, obj, "tamper_dependency_acceptance.json")

        h.run_check("verify_tamper_dependency_b_start_2", check_tamper_dependency_acceptance)

        def check_tamper_dependency_isolated():
            tampered = {
                "schedule": [
                    {"id": "a", "start": 0, "finish": 3},
                    {"id": "b", "start": 2, "finish": 4},
                ],
                "makespan": 4,
                "critical_path": 5,
                "verified": True,
            }
            verify_semantic_invalid(jobs_dep_path, tampered, "tamper_dependency_isolated.json")

        h.run_check("verify_tamper_dependency_isolated", check_tamper_dependency_isolated)

        def check_tamper_capacity():
            assert_true(
                isinstance(case2_obj, dict) and isinstance(case2_obj.get("schedule"), list),
                "case2 plan output unavailable",
            )
            obj = copy.deepcopy(case2_obj)
            b = find_entry(obj, "b")
            b["start"] = 1
            b["finish"] = 3
            verify_semantic_invalid(jobs2_path, obj, "tamper_capacity.json")

        h.run_check("verify_tamper_capacity_parallelism_1", check_tamper_capacity)

        def check_tamper_missing_task():
            obj = get_case1_schedule_copy()
            obj["schedule"] = [x for x in obj["schedule"] if x.get("id") != "c"]
            verify_semantic_invalid(jobs1_path, obj, "tamper_missing_c.json")

        h.run_check("verify_tamper_missing_task", check_tamper_missing_task)

        def check_tamper_finish():
            obj = get_case1_schedule_copy()
            find_entry(obj, "c")["finish"] = 5
            verify_semantic_invalid(jobs1_path, obj, "tamper_finish.json")

        h.run_check("verify_tamper_finish_mismatch", check_tamper_finish)

        def check_tamper_duplicate():
            obj = get_case1_schedule_copy()
            obj["schedule"].append(copy.deepcopy(find_entry(obj, "a")))
            verify_semantic_invalid(jobs1_path, obj, "tamper_duplicate.json")

        h.run_check("verify_tamper_duplicate_task", check_tamper_duplicate)

        def check_tamper_unknown_task():
            obj = get_case1_schedule_copy()
            obj["schedule"].append({"id": "unknown", "start": 6, "finish": 7})
            verify_semantic_invalid(jobs1_path, obj, "tamper_unknown.json")

        h.run_check("verify_tamper_unknown_task", check_tamper_unknown_task)

        def check_tamper_negative_start():
            obj = get_case1_schedule_copy()
            c = find_entry(obj, "c")
            c["start"] = -1
            c["finish"] = 3
            verify_semantic_invalid(jobs1_path, obj, "tamper_negative_start.json")

        h.run_check("verify_tamper_negative_start", check_tamper_negative_start)

        def check_all_violations_listed():
            obj = get_case1_schedule_copy()
            b = find_entry(obj, "b")
            b["start"] = 2
            b["finish"] = 4
            c = find_entry(obj, "c")
            c["start"] = 1
            c["finish"] = 5
            errors = verify_semantic_invalid(jobs1_path, obj, "tamper_two_violations.json")
            assert_true(
                len(errors) >= 2,
                f"verify should list all independent violations; got errors={errors!r}",
            )

        h.run_check("verify_lists_multiple_violations", check_all_violations_listed)

        def check_error_descriptions_distinguishable():
            dep_sched = {
                "schedule": [
                    {"id": "a", "start": 0, "finish": 3},
                    {"id": "b", "start": 2, "finish": 4},
                ]
            }
            dep_errors = verify_semantic_invalid(
                jobs_dep_path, dep_sched, "distinguish_dep.json"
            )

            cap_sched = copy.deepcopy(case2_obj)
            b = find_entry(cap_sched, "b")
            b["start"] = 1
            b["finish"] = 3
            cap_errors = verify_semantic_invalid(
                jobs2_path, cap_sched, "distinguish_capacity.json"
            )

            missing_sched = get_case1_schedule_copy()
            missing_sched["schedule"] = [
                x for x in missing_sched["schedule"] if x.get("id") != "c"
            ]
            missing_errors = verify_semantic_invalid(
                jobs1_path, missing_sched, "distinguish_missing.json"
            )

            finish_sched = get_case1_schedule_copy()
            find_entry(finish_sched, "c")["finish"] = 5
            finish_errors = verify_semantic_invalid(
                jobs1_path, finish_sched, "distinguish_finish.json"
            )

            serialized = [
                json.dumps(dep_errors, sort_keys=True, ensure_ascii=False),
                json.dumps(cap_errors, sort_keys=True, ensure_ascii=False),
                json.dumps(missing_errors, sort_keys=True, ensure_ascii=False),
                json.dumps(finish_errors, sort_keys=True, ensure_ascii=False),
            ]
            assert_eq(
                len(set(serialized)),
                len(serialized),
                "different violation categories must have distinguishable error descriptions",
            )

        h.run_check("verify_error_descriptions_distinguishable", check_error_descriptions_distinguishable)

        def check_structural_invalid():
            assert_true(
                isinstance(case1_obj, dict) and isinstance(case1_obj.get("schedule"), list),
                "case1 plan output unavailable",
            )

            cases = []
            cases.append(("missing_schedule_key", jobs1_path, {}, "struct_missing_key.json"))
            cases.append(("schedule_not_list", jobs1_path, {"schedule": "bad"}, "struct_not_list.json"))
            cases.append(
                (
                    "entry_missing_start",
                    jobs1_path,
                    {
                        "schedule": [
                            {"id": "a", "finish": 3},
                            {"id": "b", "start": 3, "finish": 5},
                            {"id": "c", "start": 0, "finish": 4},
                        ]
                    },
                    "struct_missing_start.json",
                )
            )
            cases.append(
                (
                    "invalid_jobs_with_schedule",
                    write_json_file(
                        "cycle_jobs_for_verify.json",
                        {
                            "parallelism": 1,
                            "jobs": [
                                {"id": "a", "deps": ["b"], "duration": 1},
                                {"id": "b", "deps": ["a"], "duration": 1},
                            ],
                        },
                    ),
                    case1_obj,
                    "struct_invalid_jobs_schedule.json",
                )
            )

            for label, jp, sched, fname in cases:
                sp = write_json_file(fname, sched)
                p, exc = safe_run_cli(["verify", jp, sp])
                assert_true(exc is None, f"{label}: execution error: {exc}")
                assert_eq(p.returncode, 2, f"{label}: structural invalid exit code")

            malformed_schedule = write_text_file("struct_malformed_schedule.json", "{bad")
            p, exc = safe_run_cli(["verify", jobs1_path, malformed_schedule])
            assert_true(exc is None, f"malformed schedule execution error: {exc}")
            assert_eq(p.returncode, 2, "malformed schedule structural exit code")

        h.run_check("verify_structural_invalid_inputs", check_structural_invalid)

    report = h.report()
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
