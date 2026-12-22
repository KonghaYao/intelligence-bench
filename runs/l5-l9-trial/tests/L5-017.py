import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

CHECKS = []
FAILURES = []


def expect(name, condition, message):
    passed = bool(condition)
    CHECKS.append({"name": name, "pass": passed})
    if not passed:
        FAILURES.append(f"{name}: {message}")


def is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def is_number(x):
    return (
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        and math.isfinite(x)
    )


def result_shape_issues(obj):
    issues = []
    if not isinstance(obj, dict):
        return ["result JSON root is not an object"]

    required = {
        "ok",
        "total_lines",
        "valid_records",
        "groups",
        "errors",
        "conflicts",
        "stages",
    }
    missing = sorted(required - set(obj.keys()))
    if missing:
        issues.append(f"missing top-level fields: {missing}")

    if "ok" in obj and type(obj["ok"]) is not bool:
        issues.append("ok is not bool")
    if "total_lines" in obj and not is_int(obj["total_lines"]):
        issues.append("total_lines is not int")
    if "valid_records" in obj and not is_int(obj["valid_records"]):
        issues.append("valid_records is not int")

    groups = obj.get("groups")
    if not isinstance(groups, dict):
        issues.append("groups is not an object")
    else:
        for gname, stats in groups.items():
            if not isinstance(gname, str):
                issues.append("group name is not string")
            if not isinstance(stats, dict):
                issues.append(f"group {gname!r} stats is not object")
                continue
            for field in ("count", "sum", "min", "max"):
                if field not in stats:
                    issues.append(f"group {gname!r} missing {field}")
            if "count" in stats and not is_int(stats["count"]):
                issues.append(f"group {gname!r} count is not int")
            for field in ("sum", "min", "max"):
                if field in stats and not is_number(stats[field]):
                    issues.append(f"group {gname!r} {field} is not finite number")

    errors = obj.get("errors")
    if not isinstance(errors, list):
        issues.append("errors is not list")
    else:
        for i, err in enumerate(errors):
            if not isinstance(err, dict):
                issues.append(f"errors[{i}] is not object")
                continue
            for field in ("file", "line", "message"):
                if field not in err:
                    issues.append(f"errors[{i}] missing {field}")
            if "file" in err and not isinstance(err["file"], str):
                issues.append(f"errors[{i}].file is not string")
            if "line" in err and (
                not is_int(err["line"]) or err["line"] < 1
            ):
                issues.append(f"errors[{i}].line is not positive int")
            if "message" in err and not isinstance(err["message"], str):
                issues.append(f"errors[{i}].message is not string")

    conflicts = obj.get("conflicts")
    if not isinstance(conflicts, list):
        issues.append("conflicts is not list")
    else:
        for i, conflict in enumerate(conflicts):
            if not isinstance(conflict, dict):
                issues.append(f"conflicts[{i}] is not object")
                continue
            if "id" not in conflict or not is_int(conflict.get("id")):
                issues.append(f"conflicts[{i}].id is not int")
            sources = conflict.get("sources")
            if not isinstance(sources, list) or not all(
                isinstance(s, str) for s in sources
            ):
                issues.append(f"conflicts[{i}].sources is not string list")

    stages = obj.get("stages")
    if not isinstance(stages, list):
        issues.append("stages is not list")
    else:
        for i, stage in enumerate(stages):
            if not isinstance(stage, dict):
                issues.append(f"stages[{i}] is not object")
                continue
            if not isinstance(stage.get("name"), str):
                issues.append(f"stages[{i}].name is not string")
            if type(stage.get("parallel")) is not bool:
                issues.append(f"stages[{i}].parallel is not bool")
            if stage.get("status") not in ("passed", "failed"):
                issues.append(f"stages[{i}].status is invalid")

    return issues


def load_json_with_key_orders(path):
    key_orders = []

    def pairs_hook(pairs):
        keys = [k for k, _ in pairs]
        key_orders.append(keys)
        return dict(pairs)

    with open(path, "r", encoding="utf-8") as f:
        obj = json.load(f, object_pairs_hook=pairs_hook)
    return obj, key_orders


def object_keys_sorted(key_orders):
    return all(
        len(keys) == len(set(keys)) and keys == sorted(keys)
        for keys in key_orders
    )


def group_mismatch(actual_groups, expected_groups):
    if not isinstance(actual_groups, dict):
        return "groups is not an object"
    if set(actual_groups.keys()) != set(expected_groups.keys()):
        return (
            f"group keys mismatch: got {sorted(actual_groups.keys())}, "
            f"expected {sorted(expected_groups.keys())}"
        )
    for name, expected in expected_groups.items():
        actual = actual_groups.get(name)
        if not isinstance(actual, dict):
            return f"group {name!r} is not an object"
        for field, expected_value in expected.items():
            if field not in actual:
                return f"group {name!r} missing {field}"
            actual_value = actual[field]
            if field == "count":
                if not is_int(actual_value):
                    return f"group {name!r}.count is not int"
            elif not is_number(actual_value):
                return f"group {name!r}.{field} is not number"
            if actual_value != expected_value:
                return (
                    f"group {name!r}.{field}: got {actual_value!r}, "
                    f"expected {expected_value!r}"
                )
    return None


def canonical_task_key(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )


def tasks_are_sorted(tasks):
    if not isinstance(tasks, list):
        return False
    keys = [canonical_task_key(x) for x in tasks]
    return keys == sorted(keys)


def write_files(base, files):
    base_path = Path(base)
    base_path.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        target = base_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def main():
    if len(sys.argv) != 2:
        expect(
            "command_line_usage",
            False,
            "usage must be: python3 check.py <workspace_dir>",
        )
        print(
            json.dumps(
                {
                    "pass": False,
                    "checks": CHECKS,
                    "failures": FAILURES,
                },
                ensure_ascii=False,
            )
        )
        return 1

    workspace = os.path.abspath(sys.argv[1])

    expect(
        "workspace_directory_exists",
        os.path.isdir(workspace),
        f"workspace directory does not exist: {workspace}",
    )
    expect(
        "deliverable_mergeflow_py_exists",
        os.path.isfile(os.path.join(workspace, "mergeflow.py")),
        "root mergeflow.py is missing",
    )

    def run_cli(*args):
        env = os.environ.copy()
        env["PYTHONPATH"] = workspace
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        cmd = [sys.executable, "-m", "mergeflow"] + [str(a) for a in args]
        return subprocess.run(
            cmd,
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def guarded(scenario_name, fn):
        try:
            fn()
        except Exception as exc:
            expect(
                f"{scenario_name}_exception",
                False,
                f"{type(exc).__name__}: {exc}",
            )

    with tempfile.TemporaryDirectory(prefix="mergeflow_accept_") as tmp:
        tmp_path = Path(tmp)

        # Three valid shards plus one non-jsonl file that must be ignored.
        valid_shards = tmp_path / "valid_shards"
        write_files(
            valid_shards,
            {
                "a.jsonl": (
                    '{"id": 2, "group": "g1", "value": 2.0, "source": "src-a"}\n'
                    '{"id": 1, "group": "g1", "value": 1.25, "source": "src-a"}\n'
                    '{"id": 4, "group": "g2", "value": -3, "source": "src-a"}\n'
                ),
                "b.jsonl": (
                    '{"id": 3, "group": "g2", "value": 4.5, "source": "src-b"}\n'
                    '{"id": 5, "group": "g1", "value": 0.75, "source": "src-b"}\n'
                ),
                "c.jsonl": (
                    '{"id": 6, "group": "g2", "value": 10, "source": "src-c"}\n'
                    '{"id": 7, "group": "g1", "value": 2.5, "source": "src-c"}\n'
                ),
                "ignore.txt": "this is not json and must be ignored\n",
            },
        )

        expected_fixed_stages = [
            ("scan", False),
            ("parse", True),
            ("merge", False),
            ("aggregate", True),
            ("verify", False),
        ]

        # 1. plan
        def test_plan():
            proc = run_cli("plan", "--input", str(valid_shards))
            expect(
                "plan_exit_code",
                proc.returncode == 0,
                f"expected 0, got {proc.returncode}; stderr={proc.stderr!r}",
            )
            plan = json.loads(proc.stdout)
            expect(
                "plan_json_object",
                isinstance(plan, dict) and isinstance(plan.get("stages"), list),
                "plan stdout is not an object containing a stages list",
            )
            stages = plan.get("stages")
            if not isinstance(stages, list):
                return
            actual_pairs = [
                (stage.get("name"), stage.get("parallel"))
                for stage in stages
                if isinstance(stage, dict)
            ]
            expect(
                "plan_stage_topology",
                len(stages) == 5 and actual_pairs == expected_fixed_stages,
                f"got {actual_pairs!r}, expected {expected_fixed_stages!r}",
            )
            all_have_tasks = all(
                isinstance(stage, dict)
                and isinstance(stage.get("tasks"), list)
                for stage in stages
            )
            expect(
                "plan_stage_tasks_present",
                all_have_tasks,
                "every stage must contain a tasks list",
            )
            all_sorted = all_have_tasks and all(
                tasks_are_sorted(stage["tasks"]) for stage in stages
            )
            expect(
                "plan_tasks_sorted",
                all_sorted,
                "stage tasks lists must be sorted",
            )
            serialized_tasks = json.dumps(
                [stage.get("tasks") for stage in stages if isinstance(stage, dict)],
                ensure_ascii=False,
            )
            expect(
                "plan_ignores_non_jsonl",
                "ignore.txt" not in serialized_tasks,
                "non-.jsonl file appeared in plan tasks",
            )

        guarded("plan", test_plan)

        # 2. first run with default workers
        default_out = tmp_path / "result_default.json"

        def test_basic_run():
            proc = run_cli(
                "run",
                "--input",
                str(valid_shards),
                "--out",
                str(default_out),
            )
            expect(
                "basic_run_exit_code",
                proc.returncode == 0,
                f"expected 0, got {proc.returncode}; stderr={proc.stderr!r}",
            )
            expect(
                "basic_run_output_written",
                default_out.is_file(),
                "result file was not written",
            )
            if not default_out.is_file():
                return

            obj, key_orders = load_json_with_key_orders(default_out)
            shape_issues = result_shape_issues(obj)
            expect(
                "basic_run_result_schema",
                not shape_issues,
                "; ".join(shape_issues),
            )
            expect(
                "basic_run_result_object_keys_sorted",
                object_keys_sorted(key_orders),
                "all JSON object keys in result must be sorted",
            )
            expect(
                "basic_run_ok_true",
                obj.get("ok") is True,
                f"ok={obj.get('ok')!r}, expected true",
            )
            expect(
                "basic_run_total_lines",
                obj.get("total_lines") == 7,
                f"total_lines={obj.get('total_lines')!r}, expected 7",
            )
            expect(
                "basic_run_valid_records",
                obj.get("valid_records") == 7,
                f"valid_records={obj.get('valid_records')!r}, expected 7",
            )

            expected_groups = {
                "g1": {
                    "count": 4,
                    "sum": 6.5,
                    "min": 0.75,
                    "max": 2.5,
                },
                "g2": {
                    "count": 3,
                    "sum": 11.5,
                    "min": -3,
                    "max": 10,
                },
            }
            mismatch = group_mismatch(obj.get("groups"), expected_groups)
            expect(
                "basic_run_groups_statistics",
                mismatch is None,
                mismatch or "",
            )
            expect(
                "basic_run_no_errors_or_conflicts",
                obj.get("errors") == [] and obj.get("conflicts") == [],
                f"errors={obj.get('errors')!r}, conflicts={obj.get('conflicts')!r}",
            )

            stages = obj.get("stages")
            stage_pairs = (
                [(s.get("name"), s.get("parallel")) for s in stages]
                if isinstance(stages, list)
                else None
            )
            statuses = (
                [s.get("status") for s in stages]
                if isinstance(stages, list)
                else None
            )
            expect(
                "basic_run_stage_topology",
                stage_pairs == expected_fixed_stages,
                f"got {stage_pairs!r}, expected {expected_fixed_stages!r}",
            )
            expect(
                "basic_run_all_stages_passed",
                statuses == ["passed"] * 5,
                f"stage statuses={statuses!r}",
            )

        guarded("basic_run", test_basic_run)

        # 3. dedupe
        dedupe_shards = tmp_path / "dedupe_shards"
        duplicate_line = (
            '{"id": 10, "group": "g", "value": 2.5, "source": "same"}\n'
        )
        write_files(
            dedupe_shards,
            {
                "a.jsonl": duplicate_line,
                "b.jsonl": duplicate_line,
            },
        )
        dedupe_out = tmp_path / "dedupe_result.json"

        def test_dedupe():
            proc = run_cli(
                "run",
                "--input",
                str(dedupe_shards),
                "--out",
                str(dedupe_out),
            )
            expect(
                "dedupe_exit_code",
                proc.returncode == 0,
                f"expected 0, got {proc.returncode}; stderr={proc.stderr!r}",
            )
            expect(
                "dedupe_output_written",
                dedupe_out.is_file(),
                "result file was not written",
            )
            if not dedupe_out.is_file():
                return
            obj = json.loads(dedupe_out.read_text(encoding="utf-8"))
            expect(
                "dedupe_ok_true",
                obj.get("ok") is True,
                f"ok={obj.get('ok')!r}",
            )
            expect(
                "dedupe_total_lines",
                obj.get("total_lines") == 2,
                f"total_lines={obj.get('total_lines')!r}, expected 2",
            )
            expect(
                "dedupe_valid_records_counted_once",
                obj.get("valid_records") == 1,
                f"valid_records={obj.get('valid_records')!r}, expected 1",
            )
            mismatch = group_mismatch(
                obj.get("groups"),
                {
                    "g": {
                        "count": 1,
                        "sum": 2.5,
                        "min": 2.5,
                        "max": 2.5,
                    }
                },
            )
            expect(
                "dedupe_groups_not_duplicated",
                mismatch is None,
                mismatch or "",
            )
            expect(
                "dedupe_no_errors_or_conflicts",
                obj.get("errors") == [] and obj.get("conflicts") == [],
                f"errors={obj.get('errors')!r}, conflicts={obj.get('conflicts')!r}",
            )

        guarded("dedupe", test_dedupe)

        # 4. conflicts: one value conflict and one group conflict
        conflict_shards = tmp_path / "conflict_shards"
        write_files(
            conflict_shards,
            {
                "a.jsonl": (
                    '{"id": 10, "group": "g1", "value": 1, "source": "src-a"}\n'
                    '{"id": 20, "group": "g1", "value": 5, "source": "src-a"}\n'
                    '{"id": 30, "group": "good", "value": 2, "source": "src-a"}\n'
                ),
                "b.jsonl": (
                    '{"id": 10, "group": "g1", "value": 2, "source": "zeta"}\n'
                    '{"id": 20, "group": "g2", "value": 5, "source": "alpha"}\n'
                ),
            },
        )
        conflict_out = tmp_path / "conflict_result.json"

        def test_conflicts():
            proc = run_cli(
                "run",
                "--input",
                str(conflict_shards),
                "--out",
                str(conflict_out),
            )
            expect(
                "conflict_exit_code_1",
                proc.returncode == 1,
                f"expected 1, got {proc.returncode}; stderr={proc.stderr!r}",
            )
            expect(
                "conflict_output_written",
                conflict_out.is_file(),
                "failed verification must still write result.json",
            )
            if not conflict_out.is_file():
                return
            obj = json.loads(conflict_out.read_text(encoding="utf-8"))
            expect(
                "conflict_ok_false",
                obj.get("ok") is False,
                f"ok={obj.get('ok')!r}",
            )
            expect(
                "conflict_total_lines",
                obj.get("total_lines") == 5,
                f"total_lines={obj.get('total_lines')!r}, expected 5",
            )
            conflicts = obj.get("conflicts")
            expected_conflicts = [
                {"id": 10, "sources": ["src-a", "zeta"]},
                {"id": 20, "sources": ["alpha", "src-a"]},
            ]
            normalized = None
            if isinstance(conflicts, list):
                normalized = []
                for c in conflicts:
                    if isinstance(c, dict):
                        normalized.append(
                            {
                                "id": c.get("id"),
                                "sources": c.get("sources"),
                            }
                        )
            expect(
                "conflicts_exact_sorted_sources",
                normalized == expected_conflicts,
                f"got {normalized!r}, expected {expected_conflicts!r}",
            )
            sources_sorted = True
            if isinstance(conflicts, list):
                for c in conflicts:
                    src = c.get("sources") if isinstance(c, dict) else None
                    if not isinstance(src, list) or src != sorted(src):
                        sources_sorted = False
            else:
                sources_sorted = False
            expect(
                "conflict_sources_lists_sorted",
                sources_sorted,
                "each conflict sources list must be sorted",
            )
            mismatch = group_mismatch(
                obj.get("groups"),
                {
                    "good": {
                        "count": 1,
                        "sum": 2,
                        "min": 2,
                        "max": 2,
                    }
                },
            )
            expect(
                "conflict_ids_excluded_from_groups",
                mismatch is None,
                mismatch or "",
            )
            expect(
                "conflict_errors_empty",
                obj.get("errors") == [],
                f"errors={obj.get('errors')!r}",
            )

        guarded("conflicts", test_conflicts)

        # 5. malformed JSON on line 2
        malformed_shards = tmp_path / "malformed_shards"
        write_files(
            malformed_shards,
            {
                "bad.jsonl": (
                    '{"id": 1, "group": "g", "value": 1, "source": "s"}\n'
                    '{"id": 2, "group": "g",\n'
                    '{"id": 3, "group": "g", "value": 3, "source": "s"}\n'
                ),
            },
        )
        malformed_out = tmp_path / "malformed_result.json"

        def test_malformed():
            proc = run_cli(
                "run",
                "--input",
                str(malformed_shards),
                "--out",
                str(malformed_out),
            )
            expect(
                "malformed_exit_code_1",
                proc.returncode == 1,
                f"expected 1, got {proc.returncode}; stderr={proc.stderr!r}",
            )
            expect(
                "malformed_output_written",
                malformed_out.is_file(),
                "failed verification must still write result.json",
            )
            if not malformed_out.is_file():
                return
            obj = json.loads(malformed_out.read_text(encoding="utf-8"))
            expect(
                "malformed_ok_false",
                obj.get("ok") is False,
                f"ok={obj.get('ok')!r}",
            )
            expect(
                "malformed_total_lines",
                obj.get("total_lines") == 3,
                f"total_lines={obj.get('total_lines')!r}, expected 3",
            )
            expect(
                "malformed_valid_records",
                obj.get("valid_records") == 2,
                f"valid_records={obj.get('valid_records')!r}, expected 2",
            )
            errors = obj.get("errors")
            error_match = False
            if isinstance(errors, list) and len(errors) == 1:
                err = errors[0]
                if isinstance(err, dict):
                    error_match = (
                        Path(str(err.get("file", ""))).name == "bad.jsonl"
                        and err.get("line") == 2
                        and isinstance(err.get("message"), str)
                        and bool(err.get("message"))
                    )
            expect(
                "malformed_error_file_and_line",
                error_match,
                f"unexpected errors: {errors!r}",
            )
            mismatch = group_mismatch(
                obj.get("groups"),
                {
                    "g": {
                        "count": 2,
                        "sum": 4,
                        "min": 1,
                        "max": 3,
                    }
                },
            )
            expect(
                "malformed_other_valid_records_aggregated",
                mismatch is None,
                mismatch or "",
            )

        guarded("malformed", test_malformed)

        # Field type error
        type_error_shards = tmp_path / "type_error_shards"
        write_files(
            type_error_shards,
            {
                "types.jsonl": (
                    '{"id": 1, "group": "g", "value": 2, "source": "s"}\n'
                    '{"id": "bad", "group": "g", "value": 3, "source": "s"}\n'
                    '{"id": 3, "group": "g", "value": 4, "source": "s"}\n'
                ),
            },
        )
        type_error_out = tmp_path / "type_error_result.json"

        def test_type_error():
            proc = run_cli(
                "run",
                "--input",
                str(type_error_shards),
                "--out",
                str(type_error_out),
            )
            expect(
                "type_error_exit_code_1",
                proc.returncode == 1,
                f"expected 1, got {proc.returncode}; stderr={proc.stderr!r}",
            )
            expect(
                "type_error_output_written",
                type_error_out.is_file(),
                "failed verification must still write result.json",
            )
            if not type_error_out.is_file():
                return
            obj = json.loads(type_error_out.read_text(encoding="utf-8"))
            errors = obj.get("errors")
            matched = (
                isinstance(errors, list)
                and len(errors) == 1
                and isinstance(errors[0], dict)
                and Path(str(errors[0].get("file", ""))).name == "types.jsonl"
                and errors[0].get("line") == 2
                and isinstance(errors[0].get("message"), str)
                and bool(errors[0].get("message"))
            )
            expect(
                "type_error_recorded_with_file_and_line",
                matched,
                f"unexpected errors: {errors!r}",
            )
            expect(
                "type_error_ok_false",
                obj.get("ok") is False,
                f"ok={obj.get('ok')!r}",
            )
            mismatch = group_mismatch(
                obj.get("groups"),
                {
                    "g": {
                        "count": 2,
                        "sum": 6,
                        "min": 2,
                        "max": 4,
                    }
                },
            )
            expect(
                "type_error_remaining_records_aggregated",
                mismatch is None,
                mismatch or "",
            )

        guarded("type_error", test_type_error)

        # 6. determinism across workers and repeated runs
        def test_determinism():
            out_w1 = tmp_path / "det_w1.json"
            out_w4 = tmp_path / "det_w4.json"
            out_w1_repeat = tmp_path / "det_w1_repeat.json"

            p1 = run_cli(
                "run",
                "--input",
                str(valid_shards),
                "--out",
                str(out_w1),
                "--workers",
                "1",
            )
            p4 = run_cli(
                "run",
                "--input",
                str(valid_shards),
                "--out",
                str(out_w4),
                "--workers",
                "4",
            )
            p1r = run_cli(
                "run",
                "--input",
                str(valid_shards),
                "--out",
                str(out_w1_repeat),
                "--workers",
                "1",
            )

            expect(
                "determinism_runs_exit_zero",
                p1.returncode == 0
                and p4.returncode == 0
                and p1r.returncode == 0,
                f"exit codes: w1={p1.returncode}, w4={p4.returncode}, "
                f"repeat={p1r.returncode}",
            )
            all_written = (
                out_w1.is_file() and out_w4.is_file() and out_w1_repeat.is_file()
            )
            expect(
                "determinism_outputs_written",
                all_written,
                "one or more determinism output files are missing",
            )
            if not all_written:
                return
            b1 = out_w1.read_bytes()
            b4 = out_w4.read_bytes()
            b1r = out_w1_repeat.read_bytes()
            expect(
                "determinism_workers_1_vs_4_byte_identical",
                b1 == b4,
                "outputs for --workers 1 and --workers 4 differ byte-for-byte",
            )
            expect(
                "determinism_repeated_run_byte_identical",
                b1 == b1r,
                "repeated identical runs differ byte-for-byte",
            )

        guarded("determinism", test_determinism)

        # Sum must accumulate in ascending id order.
        numeric_shards = tmp_path / "numeric_shards"
        write_files(
            numeric_shards,
            {
                "a.jsonl": (
                    '{"id": 1, "group": "g", "value": 1e16, "source": "a"}\n'
                ),
                "b.jsonl": (
                    '{"id": 3, "group": "g", "value": -1e16, "source": "b"}\n'
                ),
                "c.jsonl": (
                    '{"id": 2, "group": "g", "value": 1.0, "source": "c"}\n'
                ),
            },
        )
        numeric_out = tmp_path / "numeric_result.json"

        def test_numeric_order():
            proc = run_cli(
                "run",
                "--input",
                str(numeric_shards),
                "--out",
                str(numeric_out),
                "--workers",
                "4",
            )
            expect(
                "numeric_order_exit_code",
                proc.returncode == 0,
                f"expected 0, got {proc.returncode}; stderr={proc.stderr!r}",
            )
            expect(
                "numeric_order_output_written",
                numeric_out.is_file(),
                "result file was not written",
            )
            if not numeric_out.is_file():
                return
            obj = json.loads(numeric_out.read_text(encoding="utf-8"))
            groups = obj.get("groups")
            g = groups.get("g") if isinstance(groups, dict) else None
            expect(
                "numeric_sum_follows_ascending_id_order",
                isinstance(g, dict)
                and g.get("count") == 3
                and is_number(g.get("sum"))
                and g.get("sum") == 0.0,
                f"group g={g!r}; expected count=3 and sorted-id sum=0.0",
            )

        guarded("numeric_order", test_numeric_order)

        # Invalid directory: exit code 2 and no output file.
        missing_dir = tmp_path / "does_not_exist"
        no_output = tmp_path / "must_not_exist.json"

        def test_unavailable_directory():
            proc = run_cli(
                "run",
                "--input",
                str(missing_dir),
                "--out",
                str(no_output),
            )
            expect(
                "unavailable_directory_exit_code_2",
                proc.returncode == 2,
                f"expected 2, got {proc.returncode}; stderr={proc.stderr!r}",
            )
            expect(
                "unavailable_directory_no_output_written",
                not no_output.exists(),
                "output file must not be written when input directory is unavailable",
            )

        guarded("unavailable_directory", test_unavailable_directory)

        def test_plan_unavailable_directory():
            proc = run_cli("plan", "--input", str(missing_dir))
            expect(
                "plan_unavailable_directory_exit_code_2",
                proc.returncode == 2,
                f"expected 2, got {proc.returncode}; stderr={proc.stderr!r}",
            )

        guarded("plan_unavailable_directory", test_plan_unavailable_directory)

        # Invalid parameter value.
        bad_param_out = tmp_path / "bad_param_output.json"

        def test_invalid_parameter():
            proc = run_cli(
                "run",
                "--input",
                str(valid_shards),
                "--out",
                str(bad_param_out),
                "--workers",
                "not-an-integer",
            )
            expect(
                "invalid_parameter_exit_code_2",
                proc.returncode == 2,
                f"expected 2, got {proc.returncode}; stderr={proc.stderr!r}",
            )
            expect(
                "invalid_parameter_no_output_written",
                not bad_param_out.exists(),
                "output file must not be written for invalid parameters",
            )

        guarded("invalid_parameter", test_invalid_parameter)

    passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    summary = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:
        expect("unhandled_check_exception", False, f"{type(exc).__name__}: {exc}")
        print(
            json.dumps(
                {
                    "pass": False,
                    "checks": CHECKS,
                    "failures": FAILURES,
                },
                ensure_ascii=False,
            )
        )
        exit_code = 1
    sys.exit(exit_code)
