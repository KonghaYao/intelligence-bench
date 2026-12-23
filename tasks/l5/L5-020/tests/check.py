import copy
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

CHECKS = []
FAILURES = []


class AbortTest(Exception):
    pass


def add_check(name, passed, detail=""):
    CHECKS.append({"name": name, "pass": bool(passed)})
    if not passed:
        FAILURES.append(f"{name}: {detail}" if detail else name)


def require(name, condition, detail=""):
    add_check(name, condition, detail)
    if not condition:
        raise AbortTest


def run_test(name, fn):
    try:
        fn()
    except AbortTest:
        pass
    except Exception as exc:
        add_check(f"{name}.exception", False, f"{type(exc).__name__}: {exc}")


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def make_workspace(root, services, registry):
    root.mkdir(parents=True, exist_ok=True)
    services_dir = root / "services"
    services_dir.mkdir(parents=True, exist_ok=True)

    for directory, manifest in services.items():
        service_dir = services_dir / directory
        service_dir.mkdir(parents=True, exist_ok=True)
        deps_path = service_dir / "deps.json"
        if isinstance(manifest, str):
            deps_path.write_text(manifest, encoding="utf-8")
        else:
            write_json(deps_path, manifest)

    if registry is not None:
        registry_dir = root / "registry"
        registry_dir.mkdir(parents=True, exist_ok=True)
        registry_path = registry_dir / "versions.json"
        if isinstance(registry, str):
            registry_path.write_text(registry, encoding="utf-8")
        else:
            write_json(registry_path, registry)

    return root


def positive_services(constraint="^1.2.0"):
    return {
        "svc-a": {
            "name": "svc-a",
            "dependencies": {"lib-x": constraint},
            "local_deps": ["svc-b"],
        },
        "svc-b": {
            "name": "svc-b",
            "dependencies": {},
            "local_deps": [],
        },
    }


VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def validate_plan_schema(plan):
    if not isinstance(plan, dict):
        return False, "top-level value is not an object"

    required = {"ok", "order", "services", "stages", "errors"}
    missing = required - set(plan)
    if missing:
        return False, f"missing top-level keys: {sorted(missing)}"

    if type(plan["ok"]) is not bool:
        return False, "ok is not a bool"

    if not isinstance(plan["order"], list) or not all(
        isinstance(x, str) for x in plan["order"]
    ):
        return False, "order is not a list of strings"

    if not isinstance(plan["errors"], list) or not all(
        isinstance(x, str) for x in plan["errors"]
    ):
        return False, "errors is not a list of strings"

    services = plan["services"]
    if not isinstance(services, dict):
        return False, "services is not an object"

    for service_name, service in services.items():
        if not isinstance(service_name, str) or not isinstance(service, dict):
            return False, "invalid services entry"
        if "upgrades" not in service or "constraints" not in service:
            return False, f"service {service_name} lacks upgrades/constraints"
        upgrades = service["upgrades"]
        constraints = service["constraints"]
        if not isinstance(upgrades, dict) or not all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in upgrades.items()
        ):
            return False, f"invalid upgrades for {service_name}"
        if not all(VERSION_RE.fullmatch(v) for v in upgrades.values()):
            return False, f"invalid selected version in {service_name}"
        if not isinstance(constraints, dict) or not all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in constraints.items()
        ):
            return False, f"invalid constraints for {service_name}"

    stages = plan["stages"]
    if not isinstance(stages, list):
        return False, "stages is not a list"

    stage_names = []
    for stage in stages:
        if not isinstance(stage, dict):
            return False, "stage entry is not an object"
        if set(("name", "parallel", "status")) - set(stage):
            return False, "stage entry missing fields"
        if not isinstance(stage["name"], str):
            return False, "stage name is not a string"
        if type(stage["parallel"]) is not bool:
            return False, "stage parallel is not a bool"
        if stage["status"] not in ("passed", "failed", "skipped"):
            return False, f"invalid stage status: {stage['status']}"
        stage_names.append(stage["name"])

    expected_stages = {"load", "graph", "resolve", "order", "verify"}
    if len(stage_names) != 5 or set(stage_names) != expected_stages:
        return False, f"stages must contain each pipeline stage once: {stage_names}"

    return True, ""


def output_has_errors(proc):
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""

    parsed_any = False
    for text in (stdout, stderr):
        stripped = text.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except Exception:
            # Human-readable diagnostics are acceptable as "errors" output.
            return True
        parsed_any = True
        if isinstance(obj, dict) and "errors" in obj:
            errors = obj["errors"]
            if isinstance(errors, list):
                if len(errors) > 0:
                    return True
            elif errors:
                return True
        elif isinstance(obj, list) and obj:
            return True
        elif isinstance(obj, str) and obj.strip():
            return True

    if not parsed_any:
        return bool((stdout + stderr).strip())
    return False


def main():
    if len(sys.argv) != 2:
        add_check("arguments", False, "usage: python3 check.py <workspace_dir>")
        result = {"pass": False, "checks": CHECKS, "failures": FAILURES}
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    project = Path(sys.argv[1]).resolve()
    script = project / "upgrade_plan.py"

    if not project.is_dir():
        add_check("workspace_dir", False, f"not a directory: {project}")
        result = {"pass": False, "checks": CHECKS, "failures": FAILURES}
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    if not script.is_file():
        add_check("upgrade_plan.py", False, f"missing: {script}")
        result = {"pass": False, "checks": CHECKS, "failures": FAILURES}
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 1

    env = os.environ.copy()
    old_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        str(project)
        if not old_pythonpath
        else str(project) + os.pathsep + old_pythonpath
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    def run_cli(args, timeout=30):
        return subprocess.run(
            [sys.executable, str(script)] + list(args),
            cwd=str(project),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def run_plan(workspace, out_path, timeout=30):
        return run_cli(
            ["plan", "--workspace", str(workspace), "--out", str(out_path)],
            timeout=timeout,
        )

    def run_verify(workspace, plan_path, timeout=30):
        return run_cli(
            ["verify", "--workspace", str(workspace), "--plan", str(plan_path)],
            timeout=timeout,
        )

    temp_root = tempfile.TemporaryDirectory(prefix="upgrade_plan_check_")
    base = Path(temp_root.name)

    def positive_workspace():
        return make_workspace(
            base / f"positive_{len(list(base.iterdir()))}",
            positive_services(),
            {"lib-x": ["1.2.0", "2.0.0", "1.4.0"]},
        )

    def test_positive_plan():
        ws = positive_workspace()
        out = ws / "plan.json"
        proc = run_plan(ws, out)

        require(
            "positive.plan.exit0",
            proc.returncode == 0,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        require(
            "positive.plan.file_created",
            out.is_file(),
            "plan.json was not created",
        )

        try:
            plan = json.loads(out.read_text(encoding="utf-8"))
        except Exception as exc:
            require(
                "positive.plan.valid_json",
                False,
                f"{type(exc).__name__}: {exc}",
            )
            return

        schema_ok, schema_detail = validate_plan_schema(plan)
        require("positive.plan.schema", schema_ok, schema_detail)

        require(
            "positive.plan.ok_true",
            plan["ok"] is True,
            f"ok={plan['ok']!r}",
        )
        require(
            "positive.plan.order",
            plan["order"] == ["svc-b", "svc-a"],
            f"order={plan['order']!r}",
        )
        require(
            "positive.plan.errors_empty",
            plan["errors"] == [],
            f"errors={plan['errors']!r}",
        )

        services = plan["services"]
        require(
            "positive.plan.services_present",
            set(services) == {"svc-a", "svc-b"},
            f"services={sorted(services)!r}",
        )
        require(
            "positive.plan.svc_a_upgrade",
            services["svc-a"]["upgrades"].get("lib-x") == "1.4.0",
            f"upgrades={services['svc-a']['upgrades']!r}",
        )
        require(
            "positive.plan.svc_a_constraint",
            services["svc-a"]["constraints"].get("lib-x") == "^1.2.0",
            f"constraints={services['svc-a']['constraints']!r}",
        )

        stage_map = {stage["name"]: stage for stage in plan["stages"]}
        require(
            "positive.plan.stage_parallel_load",
            stage_map["load"]["parallel"] is True,
            f"load={stage_map['load']!r}",
        )
        require(
            "positive.plan.stage_parallel_graph",
            stage_map["graph"]["parallel"] is False,
            f"graph={stage_map['graph']!r}",
        )
        require(
            "positive.plan.stage_parallel_resolve",
            stage_map["resolve"]["parallel"] is True,
            f"resolve={stage_map['resolve']!r}",
        )
        require(
            "positive.plan.stage_parallel_order",
            stage_map["order"]["parallel"] is False,
            f"order={stage_map['order']!r}",
        )
        require(
            "positive.plan.stage_parallel_verify",
            stage_map["verify"]["parallel"] is False,
            f"verify={stage_map['verify']!r}",
        )
        require(
            "positive.plan.stages_passed",
            all(stage["status"] == "passed" for stage in plan["stages"]),
            f"stages={plan['stages']!r}",
        )

    def test_verify_valid_and_tampered():
        ws = positive_workspace()
        plan_path = ws / "plan.json"
        proc = run_plan(ws, plan_path)
        require(
            "verify_setup.plan_success",
            proc.returncode == 0 and plan_path.is_file(),
            f"exit={proc.returncode}, stderr={proc.stderr!r}",
        )

        valid_proc = run_verify(ws, plan_path)
        require(
            "verify.valid.exit0",
            valid_proc.returncode == 0,
            f"exit={valid_proc.returncode}, stdout={valid_proc.stdout!r}, stderr={valid_proc.stderr!r}",
        )

        base_plan = json.loads(plan_path.read_text(encoding="utf-8"))

        bad_version = copy.deepcopy(base_plan)
        bad_version["services"]["svc-a"]["upgrades"]["lib-x"] = "2.0.0"
        bad_version_path = ws / "bad_version.json"
        write_json(bad_version_path, bad_version)
        proc = run_verify(ws, bad_version_path)
        require(
            "verify.bad_version.exit1",
            proc.returncode == 1,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        require(
            "verify.bad_version.errors_nonempty",
            output_has_errors(proc),
            f"stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )

        bad_order = copy.deepcopy(base_plan)
        bad_order["order"] = ["svc-a", "svc-b"]
        bad_order_path = ws / "bad_order.json"
        write_json(bad_order_path, bad_order)
        proc = run_verify(ws, bad_order_path)
        require(
            "verify.bad_order.exit1",
            proc.returncode == 1,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        require(
            "verify.bad_order.errors_nonempty",
            output_has_errors(proc),
            f"stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )

        missing_order = copy.deepcopy(base_plan)
        missing_order["order"] = ["svc-b"]
        missing_order_path = ws / "missing_order.json"
        write_json(missing_order_path, missing_order)
        proc = run_verify(ws, missing_order_path)
        require(
            "verify.missing_order.exit1",
            proc.returncode == 1,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        require(
            "verify.missing_order.errors_nonempty",
            output_has_errors(proc),
            f"stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )

        duplicate_order = copy.deepcopy(base_plan)
        duplicate_order["order"] = ["svc-b", "svc-a", "svc-a"]
        duplicate_order_path = ws / "duplicate_order.json"
        write_json(duplicate_order_path, duplicate_order)
        proc = run_verify(ws, duplicate_order_path)
        require(
            "verify.duplicate_order.exit1",
            proc.returncode == 1,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        require(
            "verify.duplicate_order.errors_nonempty",
            output_has_errors(proc),
            f"stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )

        malformed_plan = ws / "malformed_plan.json"
        malformed_plan.write_text("{not valid json", encoding="utf-8")
        proc = run_verify(ws, malformed_plan)
        require(
            "verify.structural_invalid.exit2",
            proc.returncode == 2,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )

        structurally_missing = ws / "structurally_missing.json"
        write_json(structurally_missing, {"ok": True})
        proc = run_verify(ws, structurally_missing)
        require(
            "verify.missing_fields.exit2",
            proc.returncode == 2,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )

    def test_unsatisfiable_constraint():
        ws = make_workspace(
            base / "unsat",
            positive_services("^3.0.0"),
            {"lib-x": ["1.2.0", "1.4.0", "2.0.0"]},
        )
        out = ws / "plan.json"
        proc = run_plan(ws, out)

        require(
            "unsat.exit1",
            proc.returncode == 1,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        require(
            "unsat.plan_file_created",
            out.is_file(),
            "ok=false plan was not written",
        )

        try:
            plan = json.loads(out.read_text(encoding="utf-8"))
        except Exception as exc:
            require("unsat.plan_valid_json", False, f"{type(exc).__name__}: {exc}")
            return

        schema_ok, schema_detail = validate_plan_schema(plan)
        require("unsat.plan_schema", schema_ok, schema_detail)
        require(
            "unsat.ok_false",
            plan["ok"] is False,
            f"ok={plan['ok']!r}",
        )
        require(
            "unsat.errors_nonempty",
            isinstance(plan["errors"], list) and len(plan["errors"]) > 0,
            f"errors={plan['errors']!r}",
        )

    def test_resolve_continues_other_services():
        services = {
            "svc-a": {
                "name": "svc-a",
                "dependencies": {"lib-x": "^9.0.0"},
                "local_deps": [],
            },
            "svc-b": {
                "name": "svc-b",
                "dependencies": {"lib-y": "^1.0.0"},
                "local_deps": [],
            },
        }
        ws = make_workspace(
            base / "resolve_continue",
            services,
            {
                "lib-x": ["1.0.0", "2.0.0"],
                "lib-y": ["1.0.0", "1.5.0", "2.0.0"],
            },
        )
        out = ws / "plan.json"
        proc = run_plan(ws, out)
        require(
            "resolve_continue.exit1",
            proc.returncode == 1,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        require(
            "resolve_continue.plan_created",
            out.is_file(),
            "plan file not created",
        )

        try:
            plan = json.loads(out.read_text(encoding="utf-8"))
        except Exception as exc:
            require(
                "resolve_continue.valid_json",
                False,
                f"{type(exc).__name__}: {exc}",
            )
            return

        schema_ok, schema_detail = validate_plan_schema(plan)
        require("resolve_continue.plan_schema", schema_ok, schema_detail)
        require(
            "resolve_continue.other_service_resolved",
            plan["services"].get("svc-b", {}).get("upgrades", {}).get("lib-y")
            == "1.5.0",
            f"services={plan.get('services')!r}",
        )
        require(
            "resolve_continue.errors_nonempty",
            len(plan["errors"]) > 0,
            f"errors={plan['errors']!r}",
        )

    def test_structural_plan_errors():
        cases = []

        ws_bad_json = make_workspace(
            base / "bad_service_json",
            {"svc-a": "{broken"},
            {},
        )
        cases.append(("plan_bad_service_json", ws_bad_json))

        ws_bad_type = make_workspace(
            base / "bad_field_type",
            {
                "svc-a": {
                    "name": "svc-a",
                    "dependencies": ["lib-x"],
                    "local_deps": [],
                }
            },
            {},
        )
        cases.append(("plan_bad_field_type", ws_bad_type))

        ws_duplicate_name = make_workspace(
            base / "duplicate_service_name",
            {
                "dir-one": {
                    "name": "same-name",
                    "dependencies": {},
                    "local_deps": [],
                },
                "dir-two": {
                    "name": "same-name",
                    "dependencies": {},
                    "local_deps": [],
                },
            },
            {},
        )
        cases.append(("plan_duplicate_name", ws_duplicate_name))

        ws_bad_registry = make_workspace(
            base / "bad_registry_json",
            {
                "svc-a": {
                    "name": "svc-a",
                    "dependencies": {},
                    "local_deps": [],
                }
            },
            "{broken",
        )
        cases.append(("plan_bad_registry_json", ws_bad_registry))

        ws_missing_registry = make_workspace(
            base / "missing_registry",
            {
                "svc-a": {
                    "name": "svc-a",
                    "dependencies": {},
                    "local_deps": [],
                }
            },
            None,
        )
        cases.append(("plan_missing_registry", ws_missing_registry))

        for case_name, ws in cases:
            out = ws / "plan.json"
            proc = run_plan(ws, out)
            require(
                f"{case_name}.exit2",
                proc.returncode == 2,
                f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
            )

    def test_graph_errors():
        ws_cycle = make_workspace(
            base / "cycle",
            {
                "svc-a": {
                    "name": "svc-a",
                    "dependencies": {},
                    "local_deps": ["svc-b"],
                },
                "svc-b": {
                    "name": "svc-b",
                    "dependencies": {},
                    "local_deps": ["svc-a"],
                },
            },
            {},
        )
        proc = run_plan(ws_cycle, ws_cycle / "plan.json")
        require(
            "graph.cycle.exit2",
            proc.returncode == 2,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )

        ws_unknown = make_workspace(
            base / "unknown_local_dep",
            {
                "svc-a": {
                    "name": "svc-a",
                    "dependencies": {},
                    "local_deps": ["does-not-exist"],
                }
            },
            {},
        )
        proc = run_plan(ws_unknown, ws_unknown / "plan.json")
        require(
            "graph.unknown_service.exit2",
            proc.returncode == 2,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )

    def test_version_boundaries_and_numeric_order():
        services = {
            "svc-bound": {
                "name": "svc-bound",
                "dependencies": {
                    "lib-tilde": "~2.1.0",
                    "lib-caret": "^2.1.0",
                    "lib-exact": "1.2.0",
                    "lib-numeric": "^1.0.0",
                },
                "local_deps": [],
            }
        }
        registry = {
            "lib-tilde": ["2.1.0", "2.1.9", "2.2.0"],
            "lib-caret": ["2.1.0", "2.2.0", "2.9.9", "3.0.0"],
            "lib-exact": ["1.2.0", "1.3.0"],
            "lib-numeric": ["1.2.0", "1.10.0", "2.0.0"],
        }
        ws = make_workspace(base / "boundaries", services, registry)
        out = ws / "plan.json"
        proc = run_plan(ws, out)
        require(
            "boundary.exit0",
            proc.returncode == 0,
            f"exit={proc.returncode}, stdout={proc.stdout!r}, stderr={proc.stderr!r}",
        )
        require(
            "boundary.plan_created",
            out.is_file(),
            "plan.json not created",
        )

        try:
            plan = json.loads(out.read_text(encoding="utf-8"))
        except Exception as exc:
            require("boundary.valid_json", False, f"{type(exc).__name__}: {exc}")
            return

        schema_ok, schema_detail = validate_plan_schema(plan)
        require("boundary.schema", schema_ok, schema_detail)
        upgrades = plan["services"]["svc-bound"]["upgrades"]

        require(
            "boundary.tilde_selects_2_1_9",
            upgrades.get("lib-tilde") == "2.1.9",
            f"lib-tilde={upgrades.get('lib-tilde')!r}, upgrades={upgrades!r}",
        )
        require(
            "boundary.caret_selects_2_9_9",
            upgrades.get("lib-caret") == "2.9.9",
            f"lib-caret={upgrades.get('lib-caret')!r}, upgrades={upgrades!r}",
        )
        require(
            "boundary.exact_selects_exact",
            upgrades.get("lib-exact") == "1.2.0",
            f"lib-exact={upgrades.get('lib-exact')!r}, upgrades={upgrades!r}",
        )
        require(
            "boundary.numeric_version_order",
            upgrades.get("lib-numeric") == "1.10.0",
            f"lib-numeric={upgrades.get('lib-numeric')!r}, upgrades={upgrades!r}",
        )

    def test_lexicographic_order_and_determinism():
        services = {
            "svc-z": {
                "name": "svc-z",
                "dependencies": {},
                "local_deps": [],
            },
            "svc-a": {
                "name": "svc-a",
                "dependencies": {},
                "local_deps": [],
            },
        }
        ws = make_workspace(base / "independent", services, {})
        out1 = ws / "plan1.json"
        out2 = ws / "plan2.json"

        proc1 = run_plan(ws, out1)
        proc2 = run_plan(ws, out2)

        require(
            "determinism.run1_exit0",
            proc1.returncode == 0,
            f"exit={proc1.returncode}, stderr={proc1.stderr!r}",
        )
        require(
            "determinism.run2_exit0",
            proc2.returncode == 0,
            f"exit={proc2.returncode}, stderr={proc2.stderr!r}",
        )
        require(
            "determinism.files_created",
            out1.is_file() and out2.is_file(),
            "one or both plan files missing",
        )

        try:
            bytes1 = out1.read_bytes()
            bytes2 = out2.read_bytes()
            plan = json.loads(bytes1.decode("utf-8"))
        except Exception as exc:
            require(
                "determinism.readable_outputs",
                False,
                f"{type(exc).__name__}: {exc}",
            )
            return

        schema_ok, schema_detail = validate_plan_schema(plan)
        require("determinism.schema", schema_ok, schema_detail)
        require(
            "determinism.lexicographic_order",
            plan["order"] == ["svc-a", "svc-z"],
            f"order={plan['order']!r}",
        )
        require(
            "determinism.byte_identical",
            bytes1 == bytes2,
            "two identical runs produced different bytes",
        )

    try:
        run_test("positive_plan", test_positive_plan)
        run_test("verify_checks", test_verify_valid_and_tampered)
        run_test("unsatisfiable", test_unsatisfiable_constraint)
        run_test("resolve_continue", test_resolve_continues_other_services)
        run_test("structural_errors", test_structural_plan_errors)
        run_test("graph_errors", test_graph_errors)
        run_test("version_boundaries", test_version_boundaries_and_numeric_order)
        run_test("determinism", test_lexicographic_order_and_determinism)
    finally:
        temp_root.cleanup()

    all_passed = all(check["pass"] for check in CHECKS) and bool(CHECKS)
    result = {
        "pass": all_passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if all_passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        add_check("checker.fatal", False, f"{type(exc).__name__}: {exc}")
        result = {"pass": False, "checks": CHECKS, "failures": FAILURES}
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        sys.exit(1)
