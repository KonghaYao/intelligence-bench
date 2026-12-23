import sys
import os
import json
import re
import copy
import subprocess
import tempfile
from pathlib import Path


class Recorder:
    def __init__(self):
        self.checks = []
        self.failures = []

    def add(self, name, passed, detail=None):
        passed = bool(passed)
        self.checks.append({"name": name, "pass": passed})
        if not passed:
            msg = name
            if detail:
                msg += ": " + str(detail)
            self.failures.append(msg)

    def run(self, name, fn):
        try:
            fn()
            self.add(name, True)
        except Exception as e:
            self.add(name, False, f"{type(e).__name__}: {e}")


def flatten_text(obj):
    parts = []

    def rec(x):
        if isinstance(x, dict):
            for k, v in x.items():
                parts.append(str(k))
                rec(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                rec(v)
        elif x is None:
            pass
        elif isinstance(x, bool):
            parts.append("true" if x else "false")
        else:
            parts.append(str(x))

    rec(obj)
    return " ".join(parts)


def normalize_ws(text):
    return re.sub(r"\s+", " ", str(text)).strip()


def write_json(path, obj):
    Path(path).write_text(
        json.dumps(obj, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main():
    rec = Recorder()

    if len(sys.argv) != 2:
        rec.add("command_line", False, "usage: python3 check.py <workspace_dir>")
        print(json.dumps({"pass": False, "checks": rec.checks, "failures": rec.failures},
                         ensure_ascii=False, separators=(",", ":")))
        return 1

    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        rec.add("workspace_directory", False, f"not a directory: {workspace}")
        print(json.dumps({"pass": False, "checks": rec.checks, "failures": rec.failures},
                         ensure_ascii=False, separators=(",", ":")))
        return 1

    with tempfile.TemporaryDirectory(prefix="test_migrator_accept_") as td:
        tmp = Path(td)

        base_inventory = {
            "repo": "demo",
            "files": [
                {
                    "path": "tests/test_a.py",
                    "tests": 12,
                    "owner": "team-a",
                    "fixtures": ["db"],
                    "network": True,
                },
                {
                    "path": "tests/test_b.py",
                    "tests": 5,
                    "owner": "team-a",
                    "fixtures": [],
                    "network": False,
                },
                {
                    "path": "tests/test_c.py",
                    "tests": 8,
                    "owner": "team-b",
                    "fixtures": ["db"],
                    "network": False,
                },
            ],
            "fixtures": [
                {
                    "name": "db",
                    "owner": "platform",
                    "deps": [],
                }
            ],
            "ci": {
                "command": "pytest -q",
                "legacy_command": "python -m unittest discover -s tests",
            },
        }

        inv_path = tmp / "inv.json"
        write_json(inv_path, base_inventory)

        fake_bin = tmp / "fake_bin"
        fake_bin.mkdir()
        pytest_marker = tmp / "pytest_was_invoked.marker"
        fake_pytest = fake_bin / "pytest"
        fake_pytest.write_text(
            f"#!{sys.executable}\n"
            f"import pathlib, sys\n"
            f"pathlib.Path({str(pytest_marker)!r}).write_text('called', encoding='utf-8')\n"
            f"sys.exit(0)\n",
            encoding="utf-8",
        )
        os.chmod(fake_pytest, 0o755)

        env = os.environ.copy()
        env["PYTHONPATH"] = str(workspace)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        old_path = env.get("PATH", "")
        env["PATH"] = str(fake_bin) + (os.pathsep + old_path if old_path else "")

        def run_cli(args, timeout=15):
            return subprocess.run(
                [sys.executable, "-m", "test_migrator"] + list(args),
                cwd=str(workspace),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )

        def decode(b):
            return b.decode("utf-8", errors="replace")

        plan1_path = tmp / "plan1.json"
        plan2_path = tmp / "plan2.json"

        plan_proc = None
        plan_proc_error = None
        try:
            plan_proc = run_cli(
                ["plan", "--inventory", str(inv_path), "--out", str(plan1_path),
                 "--max-parallel", "2"]
            )
        except Exception as e:
            plan_proc_error = f"{type(e).__name__}: {e}"

        plan_obj = None
        plan_bytes1 = None

        def check_plan_exit():
            assert plan_proc_error is None, plan_proc_error
            assert plan_proc is not None, "plan command was not run"
            assert plan_proc.returncode == 0, (
                f"exit={plan_proc.returncode}, stderr={decode(plan_proc.stderr)}"
            )
            assert plan1_path.is_file(), "output plan was not created"

        rec.run("plan_valid_exit_and_output", check_plan_exit)

        def load_plan():
            nonlocal plan_obj, plan_bytes1
            assert plan1_path.is_file(), "output plan does not exist"
            plan_bytes1 = plan1_path.read_bytes()
            plan_obj = json.loads(plan_bytes1.decode("utf-8"))
            assert isinstance(plan_obj, dict), "plan root is not a JSON object"

        rec.run("plan_valid_json", load_plan)

        expected_ids = [
            "fixture:db",
            "mock:tests/test_a.py",
            "convert:tests/test_a.py",
            "convert:tests/test_b.py",
            "convert:tests/test_c.py",
            "verify:tests/test_a.py",
            "verify:tests/test_b.py",
            "verify:tests/test_c.py",
            "ci-gate",
            "cleanup:demo",
        ]

        expected_owner = {
            "fixture:db": "platform",
            "mock:tests/test_a.py": "team-a",
            "convert:tests/test_a.py": "team-a",
            "convert:tests/test_b.py": "team-a",
            "convert:tests/test_c.py": "team-b",
            "verify:tests/test_a.py": "team-a",
            "verify:tests/test_b.py": "team-a",
            "verify:tests/test_c.py": "team-b",
            "ci-gate": "ci-maintainer",
            "cleanup:demo": "ci-maintainer",
        }

        expected_deps = {
            "fixture:db": set(),
            "mock:tests/test_a.py": {"fixture:db"},
            "convert:tests/test_a.py": {"fixture:db", "mock:tests/test_a.py"},
            "convert:tests/test_b.py": set(),
            "convert:tests/test_c.py": {"fixture:db"},
            "verify:tests/test_a.py": {"convert:tests/test_a.py"},
            "verify:tests/test_b.py": {"convert:tests/test_b.py"},
            "verify:tests/test_c.py": {"convert:tests/test_c.py"},
            "ci-gate": {
                "verify:tests/test_a.py",
                "verify:tests/test_b.py",
                "verify:tests/test_c.py",
            },
            "cleanup:demo": {"ci-gate"},
        }

        build_order = [
            "fixture:db",
            "mock:tests/test_a.py",
            "convert:tests/test_a.py",
            "verify:tests/test_a.py",
            "convert:tests/test_b.py",
            "verify:tests/test_b.py",
            "convert:tests/test_c.py",
            "verify:tests/test_c.py",
            "ci-gate",
            "cleanup:demo",
        ]

        def task_map(plan):
            assert isinstance(plan, dict)
            tasks = plan.get("tasks")
            assert isinstance(tasks, list), "tasks is not an array"
            result = {}
            for t in tasks:
                assert isinstance(t, dict), "task is not an object"
                tid = t.get("id")
                assert isinstance(tid, str), "task id is not a string"
                assert tid not in result, f"duplicate task id in output: {tid}"
                result[tid] = t
            return result

        def check_summary_and_root():
            assert plan_obj is not None, "plan was not loaded"
            assert plan_obj.get("repo") == "demo", "repo mismatch"
            tasks = plan_obj.get("tasks")
            assert isinstance(tasks, list), "tasks missing or not an array"
            # The decomposition rules require all ten distinct task IDs.
            assert len(tasks) == 10, f"expected 10 tasks from decomposition rules, got {len(tasks)}"
            summary = plan_obj.get("summary")
            assert isinstance(summary, dict), "summary missing or not an object"
            assert summary.get("task_count") == len(tasks), "summary.task_count mismatch"
            waves = plan_obj.get("waves")
            assert isinstance(waves, list), "waves missing or not an array"
            assert summary.get("wave_count") == len(waves), "summary.wave_count mismatch"
            assert summary.get("file_count") == 3, "summary.file_count must be 3"

        rec.run("plan_summary_and_root", check_summary_and_root)

        def check_tasks_and_dependencies():
            assert plan_obj is not None, "plan was not loaded"
            tasks = plan_obj.get("tasks")
            assert isinstance(tasks, list), "tasks missing"
            ids = [t.get("id") for t in tasks]
            assert ids == sorted(ids), "tasks are not sorted by id ascending"
            assert set(ids) == set(expected_ids), (
                f"task id set mismatch: missing={set(expected_ids)-set(ids)}, "
                f"extra={set(ids)-set(expected_ids)}"
            )
            tm = task_map(plan_obj)
            for tid, task in tm.items():
                for key in ("id", "kind", "owner", "depends_on", "acceptance", "rollback_hint"):
                    assert key in task, f"{tid} missing field {key}"
                assert isinstance(task.get("kind"), str) and task["kind"], f"{tid} invalid kind"
                assert isinstance(task.get("owner"), str) and task["owner"], f"{tid} invalid owner"
                assert isinstance(task.get("depends_on"), list), f"{tid} depends_on is not an array"
                deps = task["depends_on"]
                assert all(isinstance(x, str) for x in deps), f"{tid} has non-string dependency"
                assert task["owner"] == expected_owner[tid], (
                    f"{tid} owner={task['owner']!r}, expected {expected_owner[tid]!r}"
                )
                assert set(deps) == expected_deps[tid], (
                    f"{tid} dependencies={deps!r}, expected {sorted(expected_deps[tid])!r}"
                )

        rec.run("task_ids_owners_dependencies", check_tasks_and_dependencies)

        def check_verify_acceptance_and_commands():
            tm = task_map(plan_obj)
            verify_counts = {
                "verify:tests/test_a.py": ("tests/test_a.py", 12),
                "verify:tests/test_b.py": ("tests/test_b.py", 5),
                "verify:tests/test_c.py": ("tests/test_c.py", 8),
            }
            for tid, (path, count) in verify_counts.items():
                acceptance = tm[tid].get("acceptance")
                text = flatten_text(acceptance)
                norm = normalize_ws(text)
                cmd_re = (
                    r"(?:^|\s)pytest\s+[\"']?"
                    + re.escape(path)
                    + r"[\"']?\s+-q(?:\s|$|[\"'.,;])"
                )
                assert re.search(cmd_re, norm), (
                    f"{tid} acceptance does not contain `pytest {path} -q`: {norm!r}"
                )
                assert re.search(r"pass(?:ed|es|ing)?|通过", text, re.I), (
                    f"{tid} acceptance does not assert passing tests"
                )
                assert re.search(r"(?<!\d)" + str(count) + r"(?!\d)", text), (
                    f"{tid} acceptance does not mention required pass count {count}"
                )

            gate_text = normalize_ws(flatten_text(tm["ci-gate"]))
            assert normalize_ws(base_inventory["ci"]["command"]) in gate_text, (
                "ci-gate does not specify ci.command"
            )
            cleanup_text = normalize_ws(flatten_text(tm["cleanup:demo"]))
            legacy = normalize_ws(base_inventory["ci"]["legacy_command"])
            assert legacy in cleanup_text, (
                "cleanup:demo does not identify ci.legacy_command to remove"
            )

        rec.run("verify_acceptance_gate_and_cleanup_commands",
                check_verify_acceptance_and_commands)

        def check_rollback_hints():
            tm = task_map(plan_obj)
            keyword_re = re.compile(
                r"restore|revert|rollback|roll\s+back|undo|original|recover|"
                r"恢复|回退|还原|撤销",
                re.I,
            )
            for tid, task in tm.items():
                hint = task.get("rollback_hint")
                text = flatten_text(hint).strip()
                assert text, f"{tid} has empty rollback_hint"
                assert keyword_re.search(text), (
                    f"{tid} rollback_hint does not express restoration/rollback intent: {text!r}"
                )

        rec.run("rollback_hints", check_rollback_hints)

        def get_wave_id_lists():
            waves = plan_obj.get("waves")
            assert isinstance(waves, list), "waves missing"
            result = []
            for i, wave in enumerate(waves):
                assert isinstance(wave, list), f"wave {i} is not an array"
                assert all(isinstance(x, str) for x in wave), f"wave {i} contains non-string id"
                result.append(list(wave))
            return result

        def reference_greedy_waves():
            done = set()
            remaining = set(build_order)
            waves = []
            while remaining:
                ready = [
                    tid for tid in build_order
                    if tid in remaining and expected_deps[tid].issubset(done)
                ]
                selected = []
                used_owners = set()
                for tid in ready:
                    if len(selected) >= 2:
                        break
                    owner = expected_owner[tid]
                    if owner in used_owners:
                        continue
                    selected.append(tid)
                    used_owners.add(owner)
                assert selected, "reference scheduler made no progress"
                waves.append(selected)
                done.update(selected)
                remaining.difference_update(selected)
            return waves

        rec.run("waves_deterministic_greedy", lambda: (
            lambda actual, expected: (
                None if actual == expected else (_ for _ in ()).throw(
                    AssertionError(f"waves mismatch: actual={actual!r}, expected={expected!r}")
                )
            )
        )(get_wave_id_lists(), reference_greedy_waves()))

        def check_wave_constraints():
            tm = task_map(plan_obj)
            waves = get_wave_id_lists()
            seen = {}
            for wi, wave in enumerate(waves):
                assert len(wave) <= 2, f"wave {wi} exceeds max-parallel 2: {wave!r}"
                owners = []
                for tid in wave:
                    assert tid in tm, f"wave {wi} contains unknown task {tid}"
                    assert tid not in seen, (
                        f"task {tid} appears more than once: waves {seen.get(tid)} and {wi}"
                    )
                    seen[tid] = wi
                    owners.append(tm[tid].get("owner"))
                assert len(owners) == len(set(owners)), (
                    f"wave {wi} has owner conflict: {owners!r}"
                )
            assert set(seen) == set(expected_ids), (
                f"not every task appears in waves exactly once: missing={set(expected_ids)-set(seen)}"
            )
            for tid, task in tm.items():
                for dep in task.get("depends_on", []):
                    assert dep in seen, f"{tid} depends on absent wave task {dep}"
                    assert seen[dep] < seen[tid], (
                        f"{tid} is in wave {seen[tid]} before dependency {dep} in wave {seen[dep]}"
                    )
            gate_wave = seen["ci-gate"]
            for tid in (
                "verify:tests/test_a.py",
                "verify:tests/test_b.py",
                "verify:tests/test_c.py",
            ):
                assert seen[tid] < gate_wave, f"{tid} is not before ci-gate"
            assert waves[-1] == ["cleanup:demo"], (
                f"cleanup:demo must be alone in the final wave, got {waves[-1]!r}"
            )

        rec.run("wave_constraints", check_wave_constraints)

        check_valid_proc = None

        def check_valid_plan_cli():
            nonlocal check_valid_proc
            assert plan1_path.is_file(), "valid plan is unavailable"
            check_valid_proc = run_cli(["check", "--plan", str(plan1_path)])
            assert check_valid_proc.returncode == 0, (
                f"check returned {check_valid_proc.returncode}, "
                f"stderr={decode(check_valid_proc.stderr)}"
            )
            assert decode(check_valid_proc.stdout).strip() == "VALID", (
                f"check stdout was not VALID: {decode(check_valid_proc.stdout)!r}"
            )

        rec.run("check_valid_plan_prints_VALID", check_valid_plan_cli)

        def run_corrupted_check(plan_mutator, filename):
            assert plan_obj is not None, "valid plan unavailable"
            bad = copy.deepcopy(plan_obj)
            plan_mutator(bad)
            pth = tmp / filename
            write_json(pth, bad)
            p = run_cli(["check", "--plan", str(pth)])
            assert p.returncode != 0, (
                f"check accepted corrupted plan {filename}; stdout={decode(p.stdout)!r}"
            )

        def find_wave_position(waves, tid):
            for wi, wave in enumerate(waves):
                for ti, x in enumerate(wave):
                    if x == tid:
                        return wi, ti
            raise AssertionError(f"task {tid} not found in waves")

        def remove_empty_waves(waves):
            waves[:] = [w for w in waves if w]

        def move_to_wave_of(plan, tid, target_tid):
            waves = plan["waves"]
            target_wave = waves[find_wave_position(waves, target_tid)[0]]
            source_wi, source_ti = find_wave_position(waves, tid)
            waves[source_wi].pop(source_ti)
            target_wave.append(tid)
            remove_empty_waves(waves)

        def mutate_early_wave(plan):
            waves = plan["waves"]
            p1 = find_wave_position(waves, "verify:tests/test_a.py")
            p2 = find_wave_position(waves, "convert:tests/test_b.py")
            waves[p1[0]][p1[1]], waves[p2[0]][p2[1]] = (
                waves[p2[0]][p2[1]],
                waves[p1[0]][p1[1]],
            )

        rec.run(
            "check_rejects_task_in_too_early_wave",
            lambda: run_corrupted_check(mutate_early_wave, "bad_early_wave.json"),
        )

        def mutate_owner_conflict(plan):
            # verify_b and verify_a share owner team-a and both become ready only
            # after their own converts; merging them keeps dependencies and capacity valid.
            move_to_wave_of(
                plan,
                "verify:tests/test_b.py",
                "verify:tests/test_a.py",
            )

        rec.run(
            "check_rejects_owner_conflict",
            lambda: run_corrupted_check(mutate_owner_conflict, "bad_owner_conflict.json"),
        )

        def mutate_duplicate_task_id(plan):
            plan["tasks"].append(copy.deepcopy(plan["tasks"][0]))

        rec.run(
            "check_rejects_duplicate_task_id",
            lambda: run_corrupted_check(mutate_duplicate_task_id, "bad_dup_id.json"),
        )

        def mutate_missing_dependency(plan):
            tm = task_map(plan)
            tm["cleanup:demo"]["depends_on"].append("does-not-exist")

        rec.run(
            "check_rejects_missing_dependency",
            lambda: run_corrupted_check(mutate_missing_dependency, "bad_missing_dep.json"),
        )

        def mutate_cycle(plan):
            tm = task_map(plan)
            tm["convert:tests/test_a.py"]["depends_on"] = ["verify:tests/test_a.py"]
            tm["verify:tests/test_a.py"]["depends_on"] = ["convert:tests/test_a.py"]

        rec.run(
            "check_rejects_dependency_cycle",
            lambda: run_corrupted_check(mutate_cycle, "bad_cycle.json"),
        )

        def mutate_verify_after_gate(plan):
            waves = plan["waves"]
            pg = find_wave_position(waves, "ci-gate")
            pv = find_wave_position(waves, "verify:tests/test_c.py")
            waves[pg[0]][pg[1]], waves[pv[0]][pv[1]] = (
                waves[pv[0]][pv[1]],
                waves[pg[0]][pg[1]],
            )
            tm = task_map(plan)
            tm["ci-gate"]["depends_on"] = []

        rec.run(
            "check_rejects_verify_at_or_after_gate",
            lambda: run_corrupted_check(mutate_verify_after_gate, "bad_verify_order.json"),
        )

        def mutate_cleanup_not_last(plan):
            move_to_wave_of(plan, "cleanup:demo", "verify:tests/test_b.py")
            tm = task_map(plan)
            tm["cleanup:demo"]["depends_on"] = []

        rec.run(
            "check_rejects_cleanup_not_last",
            lambda: run_corrupted_check(mutate_cleanup_not_last, "bad_cleanup_last.json"),
        )

        def mutate_duplicate_in_waves(plan):
            waves = plan["waves"]
            wi = find_wave_position(waves, "verify:tests/test_a.py")[0]
            waves[wi].append("verify:tests/test_a.py")

        rec.run(
            "check_rejects_duplicate_task_in_waves",
            lambda: run_corrupted_check(mutate_duplicate_in_waves, "bad_dup_wave.json"),
        )

        def mutate_overcapacity(plan):
            # Put all three verify tasks into one dependency-ready wave, give them
            # distinct owners, and keep every task exactly once. This isolates the
            # max-parallel=2 violation from owner and dependency violations.
            tm = task_map(plan)
            tm["verify:tests/test_b.py"]["owner"] = "isolated-owner-b"
            tm["verify:tests/test_c.py"]["owner"] = "isolated-owner-c"
            move_to_wave_of(
                plan,
                "verify:tests/test_c.py",
                "verify:tests/test_a.py",
            )
            move_to_wave_of(
                plan,
                "verify:tests/test_b.py",
                "verify:tests/test_a.py",
            )

        rec.run(
            "check_rejects_wave_over_parallel_limit",
            lambda: run_corrupted_check(mutate_overcapacity, "bad_capacity.json"),
        )

        def check_determinism():
            assert plan_proc is not None and plan_proc.returncode == 0, "first plan failed"
            p2 = run_cli(
                ["plan", "--inventory", str(inv_path), "--out", str(plan2_path),
                 "--max-parallel", "2"]
            )
            assert p2.returncode == 0, (
                f"second plan failed: exit={p2.returncode}, stderr={decode(p2.stderr)}"
            )
            assert plan2_path.is_file(), "second output plan not created"
            assert plan1_path.read_bytes() == plan2_path.read_bytes(), (
                "two identical plan invocations produced different bytes"
            )

        rec.run("repeat_plan_byte_identical", check_determinism)

        case_counter = [0]

        def expect_invalid_inventory(inv, max_parallel, prefix, label):
            case_counter[0] += 1
            n = case_counter[0]
            ip = tmp / f"bad_inventory_{n}.json"
            op = tmp / f"bad_output_{n}.json"
            write_json(ip, inv)
            p = run_cli(
                ["plan", "--inventory", str(ip), "--out", str(op),
                 "--max-parallel", str(max_parallel)]
            )
            err = decode(p.stderr)
            assert p.returncode == 2, (
                f"{label}: expected exit 2, got {p.returncode}; stderr={err!r}"
            )
            assert err.lstrip().startswith(prefix), (
                f"{label}: stderr must start with {prefix!r}, got {err!r}"
            )
            assert not op.exists(), f"{label}: output file was written on failure"

        def check_duplicate_path():
            inv = copy.deepcopy(base_inventory)
            inv["files"][1]["path"] = inv["files"][0]["path"]
            expect_invalid_inventory(inv, 2, "INVALID_INVENTORY:", "duplicate file path")

        rec.run("invalid_duplicate_file_path", check_duplicate_path)

        def check_nonpositive_tests():
            for value in (0, -1, -99, "3", 1.5, True):
                inv = copy.deepcopy(base_inventory)
                inv["files"][0]["tests"] = value
                expect_invalid_inventory(
                    inv, 2, "INVALID_INVENTORY:", f"invalid tests value {value!r}"
                )

        rec.run("invalid_tests_must_be_positive_integer", check_nonpositive_tests)

        def check_missing_fields():
            top_fields = ["repo", "files", "fixtures", "ci"]
            for field in top_fields:
                inv = copy.deepcopy(base_inventory)
                inv.pop(field, None)
                expect_invalid_inventory(
                    inv, 2, "INVALID_INVENTORY:", f"missing top-level field {field}"
                )

            file_fields = ["path", "tests", "owner", "fixtures", "network"]
            for field in file_fields:
                inv = copy.deepcopy(base_inventory)
                inv["files"][0].pop(field, None)
                expect_invalid_inventory(
                    inv, 2, "INVALID_INVENTORY:", f"missing file field {field}"
                )

            fixture_fields = ["name", "owner", "deps"]
            for field in fixture_fields:
                inv = copy.deepcopy(base_inventory)
                inv["fixtures"][0].pop(field, None)
                expect_invalid_inventory(
                    inv, 2, "INVALID_INVENTORY:", f"missing fixture field {field}"
                )

            ci_fields = ["command", "legacy_command"]
            for field in ci_fields:
                inv = copy.deepcopy(base_inventory)
                inv["ci"].pop(field, None)
                expect_invalid_inventory(
                    inv, 2, "INVALID_INVENTORY:", f"missing ci field {field}"
                )

        rec.run("invalid_missing_inventory_fields", check_missing_fields)

        def check_unknown_fixture():
            inv = copy.deepcopy(base_inventory)
            inv["files"][0]["fixtures"] = ["ghost"]
            expect_invalid_inventory(
                inv, 2, "UNKNOWN_FIXTURE:", "file references unknown fixture"
            )

            inv2 = copy.deepcopy(base_inventory)
            inv2["fixtures"][0]["deps"] = ["ghost"]
            expect_invalid_inventory(
                inv2, 2, "UNKNOWN_FIXTURE:", "fixture references unknown dependency"
            )

        rec.run("invalid_unknown_fixture", check_unknown_fixture)

        def check_fixture_cycle():
            inv = copy.deepcopy(base_inventory)
            inv["fixtures"] = [
                {"name": "f1", "owner": "platform", "deps": ["f2"]},
                {"name": "f2", "owner": "platform", "deps": ["f1"]},
            ]
            for f in inv["files"]:
                f["fixtures"] = []
            expect_invalid_inventory(
                inv, 2, "FIXTURE_CYCLE:", "two-fixture dependency cycle"
            )

            inv2 = copy.deepcopy(base_inventory)
            inv2["fixtures"] = [
                {"name": "selfloop", "owner": "platform", "deps": ["selfloop"]},
            ]
            for f in inv2["files"]:
                f["fixtures"] = []
            expect_invalid_inventory(
                inv2, 2, "FIXTURE_CYCLE:", "self-referential fixture cycle"
            )

        rec.run("invalid_fixture_cycle", check_fixture_cycle)

        def check_invalid_concurrency():
            for value in (0, -1, -5):
                expect_invalid_inventory(
                    copy.deepcopy(base_inventory),
                    value,
                    "INVALID_CONCURRENCY:",
                    f"max-parallel={value}",
                )

        rec.run("invalid_concurrency", check_invalid_concurrency)

        def check_schema_edges():
            inv = copy.deepcopy(base_inventory)
            inv["repo"] = ""
            expect_invalid_inventory(inv, 2, "INVALID_INVENTORY:", "empty repo")

            inv = copy.deepcopy(base_inventory)
            inv["files"] = []
            expect_invalid_inventory(inv, 2, "INVALID_INVENTORY:", "empty files")

            inv = copy.deepcopy(base_inventory)
            inv["fixtures"].append(copy.deepcopy(inv["fixtures"][0]))
            expect_invalid_inventory(inv, 2, "INVALID_INVENTORY:", "duplicate fixture name")

            inv = copy.deepcopy(base_inventory)
            inv["files"][0]["network"] = "yes"
            expect_invalid_inventory(inv, 2, "INVALID_INVENTORY:", "non-boolean network")

        rec.run("invalid_inventory_schema_edges", check_schema_edges)

        def check_no_pytest_process():
            assert not pytest_marker.exists(), (
                "the project invoked a pytest executable during planning"
            )

        rec.run("no_real_or_fake_pytest_process_called", check_no_pytest_process)

    all_ok = all(c["pass"] for c in rec.checks) and not rec.failures
    result = {
        "pass": bool(all_ok),
        "checks": rec.checks,
        "failures": rec.failures,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if all_ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        result = {
            "pass": False,
            "checks": [],
            "failures": [f"unhandled checker exception: {type(exc).__name__}: {exc}"],
        }
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        sys.exit(1)
