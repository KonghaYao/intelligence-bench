import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


class Raw:
    def __init__(self, text):
        self.text = text


DEFAULT_RULES = {
    "ports": {"min": 1024, "max": 65535},
    "replicas": {"min": 1, "max": 10},
    "prod_min_replicas": 3,
    "prod_debug_forbidden": True,
}


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def deep_copy_json(value):
    return json.loads(json.dumps(value))


def valid_configs():
    return {
        "auth.json": {
            "service": "auth",
            "port": 1024,
            "replicas": 1,
            "env": "dev",
            "depends_on": [],
        },
        "api.json": {
            "service": "api",
            "port": 65535,
            "replicas": 3,
            "env": "prod",
            "depends_on": ["auth"],
        },
        "worker.json": {
            "service": "worker",
            "port": 8080,
            "replicas": 10,
            "env": "staging",
            "depends_on": ["auth", "api"],
            "debug": False,
        },
    }


def prepare_case(root, name, configs, rules=None, write_rules=True, rules_raw=None):
    case_dir = root / name
    case_dir.mkdir(parents=True, exist_ok=False)
    configs_dir = case_dir / "configs"
    configs_dir.mkdir()

    for filename, value in configs.items():
        path = configs_dir / filename
        if isinstance(value, Raw):
            text = value.text
        else:
            text = json.dumps(value, ensure_ascii=False, indent=2)
        path.write_text(text, encoding="utf-8")

    rules_path = case_dir / "rules.json"
    if write_rules:
        if rules is None:
            rules = DEFAULT_RULES
        if isinstance(rules_raw, Raw):
            text = rules_raw.text
        else:
            text = json.dumps(rules, ensure_ascii=False, indent=2)
        rules_path.write_text(text, encoding="utf-8")

    return {
        "dir": case_dir,
        "configs": configs_dir,
        "rules": rules_path,
        "report": case_dir / "report.json",
    }


WORKSPACE = None
CFGCHECK = None


def run_cli(args, timeout=30):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [sys.executable, str(CFGCHECK)] + [str(arg) for arg in args]
    return subprocess.run(
        cmd,
        cwd=str(WORKSPACE),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
    )


def check_args(case):
    return [
        "check",
        "--configs",
        str(case["configs"]),
        "--rules",
        str(case["rules"]),
        "--report",
        str(case["report"]),
    ]


def load_and_validate_report(report_path, expected_files=None):
    require(report_path.is_file(), "report.json was not produced")
    raw = report_path.read_bytes()
    try:
        report = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise AssertionError(f"report.json is not valid UTF-8 JSON: {exc}")
    validate_report(report, expected_files=expected_files)
    return report, raw


def validate_report(report, expected_files=None):
    require(isinstance(report, dict), "report must be a JSON object")
    for key in ("ok", "stages", "summary"):
        require(key in report, f"report missing key {key!r}")
    require(isinstance(report["ok"], bool), "report.ok must be boolean")

    stages = report["stages"]
    require(isinstance(stages, list), "report.stages must be a list")
    expected_names = ["schema", "crossref", "policy", "report"]
    require(len(stages) == 4, "report must contain exactly four stages")

    names = []
    total_errors = 0

    for stage in stages:
        require(isinstance(stage, dict), "each stage must be an object")
        for key in ("name", "status", "errors"):
            require(key in stage, f"stage missing key {key!r}")
        require(isinstance(stage["name"], str), "stage.name must be a string")
        names.append(stage["name"])
        require(
            stage["status"] in ("passed", "failed", "skipped"),
            f"invalid status for stage {stage['name']!r}: {stage['status']!r}",
        )
        errors = stage["errors"]
        require(isinstance(errors, list), f"stage {stage['name']} errors must be a list")
        total_errors += len(errors)

        for error in errors:
            require(isinstance(error, dict), "each error must be an object")
            for key in ("stage", "file", "field", "message"):
                require(key in error, f"error record missing key {key!r}")
            require(
                error["stage"] == stage["name"],
                "error.stage must match its enclosing stage",
            )
            require(
                isinstance(error["file"], str) and error["file"] != "",
                "error.file must be a non-empty string",
            )
            require(
                error["field"] is None or isinstance(error["field"], str),
                "error.field must be a string or null",
            )
            require(
                isinstance(error["message"], str) and error["message"].strip() != "",
                "error.message must be a non-empty string",
            )

        keys = [
            (
                str(error["stage"]),
                str(error["file"]),
                "" if error["field"] is None else error["field"],
                error["message"],
            )
            for error in errors
        ]
        require(
            keys == sorted(keys),
            f"errors in stage {stage['name']!r} are not sorted by (stage, file, field, message)",
        )

    require(
        names == expected_names,
        f"stage names/order must be {expected_names!r}, got {names!r}",
    )

    require(
        stages[3]["status"] != "skipped",
        "report stage must execute even when earlier stages fail",
    )

    summary = report["summary"]
    require(isinstance(summary, dict), "report.summary must be an object")
    require("errors" in summary and "files" in summary, "summary must contain errors and files")
    require(is_int(summary["errors"]), "summary.errors must be an integer")
    require(is_int(summary["files"]), "summary.files must be an integer")
    require(summary["errors"] >= 0, "summary.errors must be non-negative")
    require(summary["files"] >= 0, "summary.files must be non-negative")
    require(
        summary["errors"] == total_errors,
        f"summary.errors={summary['errors']} does not match total errors {total_errors}",
    )

    if expected_files is not None:
        require(
            summary["files"] == expected_files,
            f"summary.files={summary['files']} != expected {expected_files}",
        )

    require(
        report["ok"] == (total_errors == 0),
        "report.ok must be true exactly when there are zero errors",
    )


def stage_map(report):
    return {stage["name"]: stage for stage in report["stages"]}


def require_stage_status(report, stage_name, expected):
    stages = stage_map(report)
    require(stage_name in stages, f"missing stage {stage_name!r}")
    actual = stages[stage_name]["status"]
    require(actual == expected, f"stage {stage_name!r} status {actual!r} != {expected!r}")


def filename_matches(actual_file, expected_names):
    if isinstance(expected_names, str):
        expected_names = [expected_names]
    actual_name = Path(str(actual_file)).name
    return actual_name in expected_names


def find_errors(report, stage_name, filename=None, filenames=None, field=None):
    stages = stage_map(report)
    require(stage_name in stages, f"missing stage {stage_name!r}")
    matches = []
    for error in stages[stage_name]["errors"]:
        if field is not None and error.get("field") != field:
            continue
        if filename is not None and not filename_matches(error.get("file"), filename):
            continue
        if filenames is not None and not filename_matches(error.get("file"), filenames):
            continue
        matches.append(error)
    return matches


def require_error(report, stage_name, filename=None, filenames=None, field=None, detail=""):
    matches = find_errors(
        report,
        stage_name,
        filename=filename,
        filenames=filenames,
        field=field,
    )
    require(
        len(matches) > 0,
        f"missing {stage_name} error for file={filename or filenames!r}, field={field!r} {detail}",
    )


def run_check_for_case(case):
    return run_cli(check_args(case))


def test_plan_contract(root):
    case = prepare_case(root, "plan_valid", valid_configs())
    proc = run_cli(
        [
            "plan",
            "--configs",
            str(case["configs"]),
            "--rules",
            str(case["rules"]),
        ]
    )
    require(proc.returncode == 0, f"plan exit code {proc.returncode}, stderr={proc.stderr!r}")
    try:
        output = json.loads(proc.stdout)
    except Exception as exc:
        raise AssertionError(f"plan stdout is not valid JSON: {exc}; stdout={proc.stdout!r}")

    expected = {
        "stages": [
            {"name": "schema", "parallel": True, "depends_on": []},
            {"name": "crossref", "parallel": False, "depends_on": ["schema"]},
            {"name": "policy", "parallel": False, "depends_on": ["crossref"]},
            {"name": "report", "parallel": False, "depends_on": ["policy"]},
        ]
    }
    require(output == expected, f"plan output mismatch: {output!r} != {expected!r}")
    require(isinstance(output.get("stages"), list), "plan.stages must be a list")
    for stage in output["stages"]:
        require(type(stage.get("parallel")) is bool, "parallel must be a JSON boolean")


def test_valid_check(root):
    case = prepare_case(root, "valid_check", valid_configs())
    proc = run_check_for_case(case)
    require(proc.returncode == 0, f"valid check exit code {proc.returncode}, stderr={proc.stderr!r}")
    report, _ = load_and_validate_report(case["report"], expected_files=3)
    require(report["ok"] is True, "valid report must have ok=true")
    require(report["summary"]["errors"] == 0, "valid report summary.errors must be 0")
    for name in ("schema", "crossref", "policy", "report"):
        require_stage_status(report, name, "passed")


def test_missing_service_gate(root):
    configs = {
        "bad.json": {
            "port": 8080,
            "replicas": 2,
            "env": "dev",
            "depends_on": [],
        }
    }
    case = prepare_case(root, "missing_service", configs)
    proc = run_check_for_case(case)
    require(proc.returncode == 1, f"missing service exit code must be 1, got {proc.returncode}")
    report, _ = load_and_validate_report(case["report"])
    require(report["ok"] is False, "missing-service report must have ok=false")
    require_stage_status(report, "schema", "failed")
    require_stage_status(report, "crossref", "skipped")
    require_stage_status(report, "policy", "skipped")
    require_error(report, "schema", filename="bad.json", field="service")


def test_crossref_missing_dependency(root):
    configs = {
        "a.json": {
            "service": "a",
            "port": 3000,
            "replicas": 1,
            "env": "dev",
            "depends_on": ["ghost"],
        },
        "b.json": {
            "service": "b",
            "port": 3001,
            "replicas": 1,
            "env": "staging",
            "depends_on": [],
        },
    }
    case = prepare_case(root, "crossref_missing_dep", configs)
    proc = run_check_for_case(case)
    require(proc.returncode == 1, f"missing dependency exit code must be 1, got {proc.returncode}")
    report, _ = load_and_validate_report(case["report"])
    require_stage_status(report, "schema", "passed")
    require_stage_status(report, "crossref", "failed")
    require_stage_status(report, "policy", "skipped")
    require_error(report, "crossref", filename="a.json", field="depends_on")


def test_crossref_self_dependency(root):
    configs = {
        "a.json": {
            "service": "a",
            "port": 3000,
            "replicas": 1,
            "env": "dev",
            "depends_on": ["a"],
        }
    }
    case = prepare_case(root, "crossref_self_dep", configs)
    proc = run_check_for_case(case)
    require(proc.returncode == 1, f"self dependency exit code must be 1, got {proc.returncode}")
    report, _ = load_and_validate_report(case["report"])
    require_stage_status(report, "schema", "passed")
    require_stage_status(report, "crossref", "failed")
    require_stage_status(report, "policy", "skipped")
    require_error(report, "crossref", filename="a.json", field="depends_on")


def test_crossref_duplicate_port(root):
    configs = {
        "a.json": {
            "service": "a",
            "port": 3000,
            "replicas": 1,
            "env": "dev",
            "depends_on": [],
        },
        "b.json": {
            "service": "b",
            "port": 3000,
            "replicas": 1,
            "env": "staging",
            "depends_on": [],
        },
    }
    case = prepare_case(root, "crossref_duplicate_port", configs)
    proc = run_check_for_case(case)
    require(proc.returncode == 1, f"duplicate port exit code must be 1, got {proc.returncode}")
    report, _ = load_and_validate_report(case["report"])
    require_stage_status(report, "schema", "passed")
    require_stage_status(report, "crossref", "failed")
    require_stage_status(report, "policy", "skipped")
    require_error(
        report,
        "crossref",
        filenames=["a.json", "b.json"],
        field="port",
    )


def test_policy_prod_constraints(root):
    configs = {
        "prod.json": {
            "service": "prod-service",
            "port": 3000,
            "replicas": 2,
            "env": "prod",
            "depends_on": [],
            "debug": True,
        }
    }
    case = prepare_case(root, "policy_prod_constraints", configs)
    proc = run_check_for_case(case)
    require(proc.returncode == 1, f"prod policy exit code must be 1, got {proc.returncode}")
    report, _ = load_and_validate_report(case["report"])
    require_stage_status(report, "schema", "passed")
    require_stage_status(report, "crossref", "passed")
    require_stage_status(report, "policy", "failed")
    require_error(report, "policy", filename="prod.json", field="replicas")
    require_error(report, "policy", filename="prod.json", field="debug")


def test_invalid_json_config(root):
    configs = {
        "good.json": {
            "service": "good",
            "port": 3000,
            "replicas": 1,
            "env": "dev",
            "depends_on": [],
        },
        "broken.json": Raw('{"service": "broken",'),
    }
    case = prepare_case(root, "invalid_json_config", configs)
    proc = run_check_for_case(case)
    require(proc.returncode == 1, f"invalid JSON config exit code must be 1, got {proc.returncode}")
    report, _ = load_and_validate_report(case["report"])
    require(report["ok"] is False, "invalid JSON report must have ok=false")
    require_stage_status(report, "schema", "failed")
    require_stage_status(report, "crossref", "skipped")
    require_stage_status(report, "policy", "skipped")
    require_error(report, "schema", filename="broken.json")


def test_rules_failures_exit_2_without_report(root):
    bad_missing_key = deep_copy_json(DEFAULT_RULES)
    del bad_missing_key["replicas"]

    bad_bool_type = deep_copy_json(DEFAULT_RULES)
    bad_bool_type["prod_debug_forbidden"] = "yes"

    bad_port_type = deep_copy_json(DEFAULT_RULES)
    bad_port_type["ports"]["min"] = "1024"

    variants = [
        ("rules_missing", None, None, False),
        ("rules_invalid_json", None, Raw('{"ports": '), True),
        ("rules_missing_key", bad_missing_key, None, True),
        ("rules_bad_bool_type", bad_bool_type, None, True),
        ("rules_bad_port_type", bad_port_type, None, True),
    ]

    for name, rules_obj, rules_raw, write_rules in variants:
        case = prepare_case(
            root,
            name,
            valid_configs(),
            rules=rules_obj,
            write_rules=write_rules,
            rules_raw=rules_raw,
        )
        proc = run_check_for_case(case)
        require(
            proc.returncode == 2,
            f"{name}: expected exit code 2, got {proc.returncode}, stderr={proc.stderr!r}",
        )
        require(
            not case["report"].exists(),
            f"{name}: report must not be written when rules/arguments are invalid",
        )


def test_invalid_arguments_exit_2(root):
    case = prepare_case(root, "invalid_args", valid_configs())

    proc = run_cli(
        [
            "check",
            "--configs",
            str(case["configs"]),
            "--rules",
            str(case["rules"]),
        ]
    )
    require(proc.returncode == 2, f"missing --report must exit 2, got {proc.returncode}")
    require(not case["report"].exists(), "report must not be written with missing --report")

    missing_configs = case["dir"] / "does-not-exist"
    proc = run_cli(
        [
            "check",
            "--configs",
            str(missing_configs),
            "--rules",
            str(case["rules"]),
            "--report",
            str(case["report"]),
        ]
    )
    require(proc.returncode == 2, f"unreadable configs path must exit 2, got {proc.returncode}")
    require(not case["report"].exists(), "report must not be written with unreadable configs path")

    proc = run_cli(["unknown-command"])
    require(proc.returncode == 2, f"unknown command must exit 2, got {proc.returncode}")


def test_deterministic_repeat(root):
    configs = {
        "z.json": {
            "service": "z",
            "port": "not-an-int",
            "replicas": 1,
            "env": "qa",
            "depends_on": [],
        },
        "a.json": {
            "service": "a",
            "port": 3000,
            "replicas": 0,
            "env": "dev",
            "depends_on": [],
        },
        "m.json": Raw("[1, 2, 3]"),
    }
    case = prepare_case(root, "deterministic_repeat", configs)

    proc1 = run_check_for_case(case)
    require(proc1.returncode == 1, f"first repeated run must exit 1, got {proc1.returncode}")
    require(case["report"].is_file(), "first repeated run did not create report")
    first_bytes = case["report"].read_bytes()
    report1, _ = load_and_validate_report(case["report"])

    proc2 = run_check_for_case(case)
    require(proc2.returncode == 1, f"second repeated run must exit 1, got {proc2.returncode}")
    require(case["report"].is_file(), "second repeated run did not create report")
    second_bytes = case["report"].read_bytes()
    report2, _ = load_and_validate_report(case["report"])

    require(first_bytes == second_bytes, "report.json is not byte-identical across repeated runs")

    require_stage_status(report1, "schema", "failed")
    require_stage_status(report2, "schema", "failed")
    require_error(report1, "schema", filename="z.json", field="port")
    require_error(report1, "schema", filename="z.json", field="env")
    require_error(report1, "schema", filename="a.json", field="replicas")
    require_error(report1, "schema", filename="m.json")


def test_schema_all_errors_and_types(root):
    configs = {
        "rootarray.json": [1, 2],
        "badtypes.json": {
            "service": 123,
            "port": "8080",
            "replicas": 2.5,
            "env": "qa",
            "depends_on": "auth",
            "debug": "yes",
        },
        "low.json": {
            "service": "low",
            "port": 1023,
            "replicas": 0,
            "env": "dev",
            "depends_on": [],
        },
        "high.json": {
            "service": "high",
            "port": 65536,
            "replicas": 11,
            "env": "prod",
            "depends_on": [],
        },
        "depsbad.json": {
            "service": "depsbad",
            "port": 9000,
            "replicas": 1,
            "env": "dev",
            "depends_on": ["auth", 123],
        },
    }
    case = prepare_case(root, "schema_all_errors", configs)
    proc = run_check_for_case(case)
    require(proc.returncode == 1, f"schema errors exit code must be 1, got {proc.returncode}")
    report, _ = load_and_validate_report(case["report"])
    require_stage_status(report, "schema", "failed")
    require_stage_status(report, "crossref", "skipped")
    require_stage_status(report, "policy", "skipped")

    require_error(report, "schema", filename="rootarray.json")
    for field in ("service", "port", "replicas", "env", "depends_on", "debug"):
        require_error(report, "schema", filename="badtypes.json", field=field)

    require_error(report, "schema", filename="low.json", field="port")
    require_error(report, "schema", filename="low.json", field="replicas")
    require_error(report, "schema", filename="high.json", field="port")
    require_error(report, "schema", filename="high.json", field="replicas")
    require_error(report, "schema", filename="depsbad.json", field="depends_on")


def test_duplicate_service_schema(root):
    configs = {
        "a.json": {
            "service": "duplicate",
            "port": 3000,
            "replicas": 1,
            "env": "dev",
            "depends_on": [],
        },
        "b.json": {
            "service": "duplicate",
            "port": 3001,
            "replicas": 1,
            "env": "staging",
            "depends_on": [],
        },
    }
    case = prepare_case(root, "duplicate_service", configs)
    proc = run_check_for_case(case)
    require(proc.returncode == 1, f"duplicate service exit code must be 1, got {proc.returncode}")
    report, _ = load_and_validate_report(case["report"])
    require_stage_status(report, "schema", "failed")
    require_stage_status(report, "crossref", "skipped")
    require_stage_status(report, "policy", "skipped")
    require_error(
        report,
        "schema",
        filenames=["a.json", "b.json"],
        field="service",
    )


def test_missing_required_fields(root):
    configs = {
        "missing.json": {
            "service": "only-service",
        }
    }
    case = prepare_case(root, "missing_required", configs)
    proc = run_check_for_case(case)
    require(proc.returncode == 1, f"missing required fields must exit 1, got {proc.returncode}")
    report, _ = load_and_validate_report(case["report"])
    require_stage_status(report, "schema", "failed")
    for field in ("port", "replicas", "env", "depends_on"):
        require_error(report, "schema", filename="missing.json", field=field)


def test_rules_dynamic_behavior(root):
    custom_rules = {
        "ports": {"min": 2000, "max": 5000},
        "replicas": {"min": 2, "max": 6},
        "prod_min_replicas": 5,
        "prod_debug_forbidden": False,
    }
    configs = {
        "base.json": {
            "service": "base",
            "port": 2000,
            "replicas": 2,
            "env": "dev",
            "depends_on": [],
        },
        "prod_bad.json": {
            "service": "prod-bad",
            "port": 4000,
            "replicas": 4,
            "env": "prod",
            "depends_on": [],
            "debug": False,
        },
        "prod_ok.json": {
            "service": "prod-ok",
            "port": 5000,
            "replicas": 5,
            "env": "prod",
            "depends_on": [],
            "debug": True,
        },
    }
    case = prepare_case(root, "rules_dynamic_policy", configs, rules=custom_rules)
    proc = run_check_for_case(case)
    require(proc.returncode == 1, f"custom prod_min failure must exit 1, got {proc.returncode}")
    report, _ = load_and_validate_report(case["report"])
    require_stage_status(report, "schema", "passed")
    require_stage_status(report, "crossref", "passed")
    require_stage_status(report, "policy", "failed")
    require_error(report, "policy", filename="prod_bad.json", field="replicas")
    require(
        len(find_errors(report, "policy", field="debug")) == 0,
        "prod_debug_forbidden=false must not reject debug=true",
    )
    require(
        len(find_errors(report, "policy", filename="prod_ok.json")) == 0,
        "prod_ok.json should satisfy custom prod_min_replicas and allowed debug",
    )

    bound_configs = {
        "lowport.json": {
            "service": "lowport",
            "port": 1999,
            "replicas": 2,
            "env": "dev",
            "depends_on": [],
        },
        "highport.json": {
            "service": "highport",
            "port": 5001,
            "replicas": 2,
            "env": "dev",
            "depends_on": [],
        },
        "lowrep.json": {
            "service": "lowrep",
            "port": 3000,
            "replicas": 1,
            "env": "dev",
            "depends_on": [],
        },
        "highrep.json": {
            "service": "highrep",
            "port": 3001,
            "replicas": 7,
            "env": "dev",
            "depends_on": [],
        },
    }
    case2 = prepare_case(root, "rules_dynamic_bounds", bound_configs, rules=custom_rules)
    proc2 = run_check_for_case(case2)
    require(proc2.returncode == 1, f"custom bounds failure must exit 1, got {proc2.returncode}")
    report2, _ = load_and_validate_report(case2["report"])
    require_stage_status(report2, "schema", "failed")
    require_error(report2, "schema", filename="lowport.json", field="port")
    require_error(report2, "schema", filename="highport.json", field="port")
    require_error(report2, "schema", filename="lowrep.json", field="replicas")
    require_error(report2, "schema", filename="highrep.json", field="replicas")


def emit_result(checks, failures):
    passed = len(failures) == 0 and all(item["pass"] for item in checks)
    payload = {
        "pass": bool(passed),
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0 if passed else 1


def main():
    global WORKSPACE, CFGCHECK

    if len(sys.argv) != 2:
        checks = [{"name": "cli_usage", "pass": False}]
        failures = ["usage: python3 check.py <workspace_dir>"]
        return emit_result(checks, failures)

    workspace = Path(sys.argv[1]).resolve()
    cfgcheck = workspace / "cfgcheck.py"

    if not workspace.is_dir():
        checks = [{"name": "workspace_exists", "pass": False}]
        failures = [f"workspace directory does not exist: {workspace}"]
        return emit_result(checks, failures)

    if not cfgcheck.is_file():
        checks = [{"name": "cfgcheck_exists", "pass": False}]
        failures = [f"cfgcheck.py not found at workspace root: {cfgcheck}"]
        return emit_result(checks, failures)

    WORKSPACE = workspace
    CFGCHECK = cfgcheck

    checks = []
    failures = []

    def add_check(name, fn, *args):
        try:
            fn(*args)
            checks.append({"name": name, "pass": True})
        except Exception as exc:
            message = f"{name}: {type(exc).__name__}: {exc}"
            checks.append({"name": name, "pass": False})
            failures.append(message)

    with tempfile.TemporaryDirectory(prefix="cfgcheck_accept_") as temp_dir:
        root = Path(temp_dir)
        add_check("plan_contract", test_plan_contract, root)
        add_check("valid_check", test_valid_check, root)
        add_check("missing_service_gate", test_missing_service_gate, root)
        add_check("crossref_missing_dependency", test_crossref_missing_dependency, root)
        add_check("crossref_self_dependency", test_crossref_self_dependency, root)
        add_check("crossref_duplicate_port", test_crossref_duplicate_port, root)
        add_check("policy_prod_constraints", test_policy_prod_constraints, root)
        add_check("invalid_json_config", test_invalid_json_config, root)
        add_check(
            "rules_failures_exit_2_without_report",
            test_rules_failures_exit_2_without_report,
            root,
        )
        add_check("invalid_arguments_exit_2", test_invalid_arguments_exit_2, root)
        add_check("deterministic_repeat", test_deterministic_repeat, root)
        add_check("schema_all_errors_and_types", test_schema_all_errors_and_types, root)
        add_check("duplicate_service_schema", test_duplicate_service_schema, root)
        add_check("missing_required_fields", test_missing_required_fields, root)
        add_check("rules_dynamic_behavior", test_rules_dynamic_behavior, root)

    return emit_result(checks, failures)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as top_exc:
        fallback_checks = [{"name": "check_script_internal", "pass": False}]
        fallback_failures = [f"internal error: {type(top_exc).__name__}: {top_exc}"]
        sys.exit(emit_result(fallback_checks, fallback_failures))
