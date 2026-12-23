import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REGION = "west"
ENV = "prod"
EXPECTED_LAYERS = [
    "base.json",
    f"regions/{REGION}.json",
    f"envs/{ENV}.json",
]

CHECKS = []
FAILURES = []
KNOWN_CODES = {
    "MISSING_REQUIRED",
    "TYPE_MISMATCH",
    "UNKNOWN_KEY",
    "SECRET_LEAK",
}
CODE_TO_COUNTER = {
    "MISSING_REQUIRED": "missing_required",
    "TYPE_MISMATCH": "type_mismatch",
    "UNKNOWN_KEY": "unknown_key",
    "SECRET_LEAK": "secret_leak",
}


def must(condition, message):
    if not condition:
        raise AssertionError(message)


def canonical_json(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def same_json(actual, expected):
    return canonical_json(actual) == canonical_json(expected)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def write_raw(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


def read_json_file(path):
    must(path.is_file(), f"expected JSON file was not created: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise AssertionError(f"file is not valid UTF-8: {path}: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"file is not valid JSON: {path}: {exc}") from exc


def run_cli(workspace, root, out_config, out_report):
    command = [
        sys.executable,
        "-m",
        "config_release",
        "build",
        "--root",
        str(root),
        "--region",
        REGION,
        "--env",
        ENV,
        "--out-config",
        str(out_config),
        "--out-report",
        str(out_report),
    ]
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(workspace)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        command,
        cwd=str(workspace),
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )


def setup_case(temp_dir, base, region, env, schema):
    root = Path(temp_dir) / "config"
    out_dir = Path(temp_dir) / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    write_json(root / "base.json", base)
    write_json(root / "regions" / f"{REGION}.json", region)
    write_json(root / "envs" / f"{ENV}.json", env)
    write_json(root / "schema.json", schema)
    return root, out_dir, out_dir / "config.json", out_dir / "report.json"


def invoke(workspace, root, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    out_config = out_dir / "config.json"
    out_report = out_dir / "report.json"
    process = run_cli(workspace, root, out_config, out_report)
    return process, out_config, out_report


def validate_report_shape(report, expected_layers=None):
    must(isinstance(report, dict), "report root must be a JSON object")
    for key in (
        "accepted",
        "layers",
        "resolved",
        "redacted",
        "issues",
        "checks",
        "summary",
    ):
        must(key in report, f"report is missing required field: {key}")

    must(type(report["accepted"]) is bool, "accepted must be a JSON boolean")
    must(isinstance(report["resolved"], dict), "resolved must be an object")
    must(isinstance(report["redacted"], dict), "redacted must be an object")

    layers = report["layers"]
    must(isinstance(layers, list), "layers must be an array")
    must(all(isinstance(item, str) for item in layers), "layers must contain strings")
    if expected_layers is not None:
        must(layers == expected_layers, f"layers mismatch: got {layers!r}")

    issues = report["issues"]
    must(isinstance(issues, list), "issues must be an array")
    counted = {
        "missing_required": 0,
        "type_mismatch": 0,
        "unknown_key": 0,
        "secret_leak": 0,
    }

    for issue in issues:
        must(isinstance(issue, dict), "each issue must be an object")
        for key in ("code", "path", "detail"):
            must(key in issue, f"issue is missing field {key}")
            must(isinstance(issue[key], str), f"issue field {key} must be a string")
        must(issue["code"] in KNOWN_CODES, f"unknown issue code: {issue['code']!r}")
        counted[CODE_TO_COUNTER[issue["code"]]] += 1

    sorted_issues = sorted(
        issues,
        key=lambda item: (item["code"], item["path"], item["detail"]),
    )
    must(issues == sorted_issues, "issues are not sorted by (code, path, detail)")

    checks = report["checks"]
    must(isinstance(checks, dict), "checks must be an object")
    for name, expected_count in counted.items():
        must(name in checks, f"checks is missing field: {name}")
        must(type(checks[name]) is int, f"checks.{name} must be an integer")
        must(
            checks[name] == expected_count,
            f"checks.{name}={checks[name]!r}, expected {expected_count}",
        )

    summary = report["summary"]
    must(isinstance(summary, dict), "summary must be an object")
    for key in ("layer_count", "leaf_count", "issue_count"):
        must(key in summary, f"summary is missing field: {key}")
        must(type(summary[key]) is int, f"summary.{key} must be an integer")
        must(summary[key] >= 0, f"summary.{key} must be non-negative")

    must(
        summary["layer_count"] == len(layers),
        f"summary.layer_count={summary['layer_count']} != len(layers)={len(layers)}",
    )
    must(
        summary["issue_count"] == len(issues),
        f"summary.issue_count={summary['issue_count']} != len(issues)={len(issues)}",
    )


def validate_rejected(process, out_config, out_report):
    must(
        process.returncode == 1,
        f"expected exit code 1, got {process.returncode}; stderr={process.stderr!r}",
    )
    must(
        not out_config.exists(),
        f"config must not be written when validation fails: {out_config}",
    )
    report = read_json_file(out_report)
    validate_report_shape(report, EXPECTED_LAYERS)
    must(report["accepted"] is False, "accepted must be false on validation failure")
    return report


def issue_pairs(report):
    return [(issue["code"], issue["path"]) for issue in report["issues"]]


def minimal_schema():
    return {"type": "object", "properties": {}}


def test_positive_three_layer_merge(workspace):
    base = {
        "service": {
            "name": "base-service",
            "owner": "运维组",
            "replicas": 2,
        },
        "db": {
            "host": "base.db.local",
            "pool": 5,
            "password": "vault://secret/db",
        },
        "flags": {"debug": False},
    }
    region = {
        "service": {"name": "region-service"},
        "db": {"host": "region.db.local"},
    }
    env = {
        "service": {"replicas": 4},
        "db": {"port": 5432},
        "flags": {"debug": True},
    }
    schema = {
        "type": "object",
        "required": ["service", "db"],
        "properties": {
            "service": {
                "type": "object",
                "required": ["name", "owner", "replicas"],
                "properties": {
                    "name": {"type": "string"},
                    "owner": {"type": "string"},
                    "replicas": {"type": "integer"},
                },
            },
            "db": {
                "type": "object",
                "required": ["host", "port", "password"],
                "properties": {
                    "host": {"type": "string"},
                    "port": {"type": "integer"},
                    "pool": {"type": "integer"},
                    "password": {"type": "string"},
                },
            },
            "flags": {
                "type": "object",
                "properties": {
                    "debug": {"type": "boolean"},
                },
            },
        },
        "secret_keys": ["password"],
    }
    expected = {
        "service": {
            "name": "region-service",
            "owner": "运维组",
            "replicas": 4,
        },
        "db": {
            "host": "region.db.local",
            "pool": 5,
            "password": "vault://secret/db",
            "port": 5432,
        },
        "flags": {"debug": True},
    }
    expected_redacted = {
        "service": {
            "name": "region-service",
            "owner": "运维组",
            "replicas": 4,
        },
        "db": {
            "host": "region.db.local",
            "pool": 5,
            "password": "***",
            "port": 5432,
        },
        "flags": {"debug": True},
    }

    with tempfile.TemporaryDirectory(prefix="cr_positive_") as temp_dir:
        root, out_dir, out_config, out_report = setup_case(
            temp_dir, base, region, env, schema
        )
        process, out_config, out_report = invoke(workspace, root, out_dir)
        must(
            process.returncode == 0,
            f"expected exit code 0, got {process.returncode}; "
            f"stderr={process.stderr[:1000]!r}",
        )
        config = read_json_file(out_config)
        report = read_json_file(out_report)

        must(
            same_json(config, expected),
            f"merged config mismatch: got {config!r}, expected {expected!r}",
        )
        validate_report_shape(report, EXPECTED_LAYERS)
        must(report["accepted"] is True, "accepted must be true")
        must(report["issues"] == [], "valid build must have no issues")
        must(
            same_json(report["resolved"], expected),
            "report.resolved does not match merged config",
        )
        must(
            same_json(report["redacted"], expected_redacted),
            f"redacted mismatch: got {report['redacted']!r}",
        )
        must(
            report["summary"]["leaf_count"] == 8,
            f"leaf_count should be 8, got {report['summary']['leaf_count']}",
        )
        must(
            report["summary"]["layer_count"] == 3,
            "layer_count should be 3",
        )
        must(
            report["summary"]["issue_count"] == 0,
            "issue_count should be 0",
        )

        config_bytes_first = out_config.read_bytes()
        report_bytes_first = out_report.read_bytes()

        time.sleep(1.1)
        process_second, out_config, out_report = invoke(workspace, root, out_dir)
        must(
            process_second.returncode == 0,
            f"second run failed with exit code {process_second.returncode}; "
            f"stderr={process_second.stderr[:1000]!r}",
        )
        must(
            out_config.read_bytes() == config_bytes_first,
            "config output is not byte-identical across repeated runs",
        )
        must(
            out_report.read_bytes() == report_bytes_first,
            "report output is not byte-identical across repeated runs",
        )


def item_schema(type_name, dialect):
    if dialect == "node":
        return {"type": type_name}
    return type_name


def run_array_replacement_attempt(workspace, dialect):
    base = {
        "arr": ["base1", "base2"],
        "nested": {
            "keep": "yes",
            "nums": [1, 2],
        },
    }
    region = {
        "arr": ["region1"],
        "nested": {"nums": [3]},
    }
    env = {
        "arr": ["env1", "env2", "env3"],
    }
    schema = {
        "type": "object",
        "required": ["arr", "nested"],
        "properties": {
            "arr": {
                "type": "array",
                "items": item_schema("string", dialect),
            },
            "nested": {
                "type": "object",
                "required": ["keep", "nums"],
                "properties": {
                    "keep": {"type": "string"},
                    "nums": {
                        "type": "array",
                        "items": item_schema("integer", dialect),
                    },
                },
            },
        },
        "secret_keys": [],
    }
    expected = {
        "arr": ["env1", "env2", "env3"],
        "nested": {
            "keep": "yes",
            "nums": [3],
        },
    }

    with tempfile.TemporaryDirectory(prefix="cr_arrays_") as temp_dir:
        root, out_dir, _, _ = setup_case(temp_dir, base, region, env, schema)
        process, out_config, out_report = invoke(workspace, root, out_dir)
        must(
            process.returncode == 0,
            f"expected exit 0, got {process.returncode}; "
            f"stderr={process.stderr[:500]!r}",
        )
        config = read_json_file(out_config)
        must(
            same_json(config, expected),
            f"array replacement mismatch: got {config!r}",
        )
        report = read_json_file(out_report)
        validate_report_shape(report, EXPECTED_LAYERS)
        must(report["accepted"] is True, "accepted must be true")
        must(
            same_json(report["resolved"], expected),
            "resolved mismatch in array replacement case",
        )


def test_array_replacement(workspace):
    errors = []
    for dialect in ("node", "string"):
        try:
            run_array_replacement_attempt(workspace, dialect)
            return
        except Exception as exc:
            errors.append(f"{dialect}: {exc}")
    raise AssertionError("array replacement failed in both item schema forms: " + " | ".join(errors))


def run_array_item_mismatch_attempt(workspace, dialect):
    schema = {
        "type": "object",
        "properties": {
            "nums": {
                "type": "array",
                "items": item_schema("integer", dialect),
            }
        },
        "secret_keys": [],
    }
    base = {"nums": [1, "bad", 3]}
    region = {}
    env = {}

    with tempfile.TemporaryDirectory(prefix="cr_array_bad_") as temp_dir:
        root, out_dir, _, _ = setup_case(temp_dir, base, region, env, schema)
        process, out_config, out_report = invoke(workspace, root, out_dir)
        report = validate_rejected(process, out_config, out_report)
        issues = report["issues"]
        must(len(issues) >= 1, "expected at least one TYPE_MISMATCH issue")
        must(
            all(issue["code"] == "TYPE_MISMATCH" for issue in issues),
            f"unexpected issue codes: {issues!r}",
        )
        must(
            all(issue["path"] == "nums" for issue in issues),
            f"array item path must be 'nums' without index: {issues!r}",
        )


def test_array_item_type_mismatch(workspace):
    errors = []
    for dialect in ("node", "string"):
        try:
            run_array_item_mismatch_attempt(workspace, dialect)
            return
        except Exception as exc:
            errors.append(f"{dialect}: {exc}")
    raise AssertionError("array item mismatch failed in both item schema forms: " + " | ".join(errors))


def test_secret_leak_string_and_integer(workspace):
    schema = {
        "type": "object",
        "properties": {
            "password": {"type": "string"},
            "token": {"type": "integer"},
        },
        "secret_keys": ["password", "token"],
    }
    base = {"password": "plaintext-password", "token": 12345}
    region = {}
    env = {}
    expected_resolved = {"password": "plaintext-password", "token": 12345}
    expected_redacted = {"password": "***", "token": "***"}

    with tempfile.TemporaryDirectory(prefix="cr_secret_leak_") as temp_dir:
        root, out_dir, _, _ = setup_case(temp_dir, base, region, env, schema)
        process, out_config, out_report = invoke(workspace, root, out_dir)
        report = validate_rejected(process, out_config, out_report)

        pairs = issue_pairs(report)
        expected_pairs = [
            ("SECRET_LEAK", "password"),
            ("SECRET_LEAK", "token"),
        ]
        must(
            sorted(pairs) == sorted(expected_pairs),
            f"secret leak issues mismatch: got {pairs!r}",
        )
        must(
            same_json(report["resolved"], expected_resolved),
            "resolved should retain original leaked values",
        )
        must(
            same_json(report["redacted"], expected_redacted),
            f"redacted values mismatch: got {report['redacted']!r}",
        )
        must(
            report["checks"]["secret_leak"] == 2,
            "secret_leak count should be 2",
        )
        for name in ("missing_required", "type_mismatch", "unknown_key"):
            must(
                report["checks"][name] == 0,
                f"{name} should be zero in secret leak test",
            )


def test_secret_key_matching_and_allowed_references(workspace):
    properties = {
        "password": {"type": "string"},
        "DB_PASSWORD": {"type": "string"},
        "user_password_hash": {"type": "string"},
        "apiKey": {"type": "string"},
        "service_token": {"type": "string"},
        "passwordless": {"type": "string"},
        "tokenizer": {"type": "string"},
    }
    schema = {
        "type": "object",
        "properties": properties,
        "secret_keys": ["password", "token", "apikey"],
    }
    base = {
        "password": "vault://secret/password",
        "DB_PASSWORD": "env:DB_PASSWORD",
        "user_password_hash": "env:USER_PASSWORD_HASH",
        "apiKey": "vault://secret/api",
        "service_token": "env:SERVICE_TOKEN",
        "passwordless": "plaintext-not-secret",
        "tokenizer": "plaintext-not-secret",
    }
    region = {}
    env = {}
    expected_redacted = {
        "password": "***",
        "DB_PASSWORD": "***",
        "user_password_hash": "***",
        "apiKey": "***",
        "service_token": "***",
        "passwordless": "plaintext-not-secret",
        "tokenizer": "plaintext-not-secret",
    }

    with tempfile.TemporaryDirectory(prefix="cr_secret_match_") as temp_dir:
        root, out_dir, _, _ = setup_case(temp_dir, base, region, env, schema)
        process, out_config, out_report = invoke(workspace, root, out_dir)
        must(
            process.returncode == 0,
            f"expected exit 0, got {process.returncode}; "
            f"stderr={process.stderr[:500]!r}",
        )
        config = read_json_file(out_config)
        report = read_json_file(out_report)
        must(same_json(config, base), "valid secret references must be accepted")
        validate_report_shape(report, EXPECTED_LAYERS)
        must(report["accepted"] is True, "accepted must be true")
        must(report["issues"] == [], "no issues expected")
        must(
            same_json(report["redacted"], expected_redacted),
            f"secret redaction/matching mismatch: got {report['redacted']!r}",
        )


def test_missing_required(workspace):
    schema = {
        "type": "object",
        "required": ["db"],
        "properties": {
            "db": {
                "type": "object",
                "required": ["host"],
                "properties": {
                    "host": {"type": "string"},
                },
            }
        },
        "secret_keys": [],
    }
    base = {"db": {}}

    with tempfile.TemporaryDirectory(prefix="cr_missing_") as temp_dir:
        root, out_dir, _, _ = setup_case(temp_dir, base, {}, {}, schema)
        process, out_config, out_report = invoke(workspace, root, out_dir)
        report = validate_rejected(process, out_config, out_report)
        must(
            issue_pairs(report) == [("MISSING_REQUIRED", "db.host")],
            f"missing required issue mismatch: {report['issues']!r}",
        )
        must(
            report["checks"]["missing_required"] == 1,
            "missing_required count should be 1",
        )


def test_type_mismatch_integer(workspace):
    schema = {
        "type": "object",
        "properties": {
            "db": {
                "type": "object",
                "properties": {
                    "replicas": {"type": "integer"},
                },
            }
        },
        "secret_keys": [],
    }
    base = {"db": {"replicas": "two"}}

    with tempfile.TemporaryDirectory(prefix="cr_type_") as temp_dir:
        root, out_dir, _, _ = setup_case(temp_dir, base, {}, {}, schema)
        process, out_config, out_report = invoke(workspace, root, out_dir)
        report = validate_rejected(process, out_config, out_report)
        must(
            issue_pairs(report) == [("TYPE_MISMATCH", "db.replicas")],
            f"type mismatch issue mismatch: {report['issues']!r}",
        )
        must(
            report["checks"]["type_mismatch"] == 1,
            "type_mismatch count should be 1",
        )


def test_unknown_key(workspace):
    schema = {
        "type": "object",
        "properties": {
            "db": {
                "type": "object",
                "properties": {
                    "host": {"type": "string"},
                },
            }
        },
        "secret_keys": [],
    }
    base = {"db": {"host": "ok", "extra": True}}

    with tempfile.TemporaryDirectory(prefix="cr_unknown_") as temp_dir:
        root, out_dir, _, _ = setup_case(temp_dir, base, {}, {}, schema)
        process, out_config, out_report = invoke(workspace, root, out_dir)
        report = validate_rejected(process, out_config, out_report)
        must(
            issue_pairs(report) == [("UNKNOWN_KEY", "db.extra")],
            f"unknown key issue mismatch: {report['issues']!r}",
        )
        must(
            report["checks"]["unknown_key"] == 1,
            "unknown_key count should be 1",
        )


def test_strict_integer_boolean_distinction(workspace):
    schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer"},
            "enabled": {"type": "boolean"},
        },
        "secret_keys": [],
    }
    base = {"count": True, "enabled": 1}

    with tempfile.TemporaryDirectory(prefix="cr_bool_int_") as temp_dir:
        root, out_dir, _, _ = setup_case(temp_dir, base, {}, {}, schema)
        process, out_config, out_report = invoke(workspace, root, out_dir)
        report = validate_rejected(process, out_config, out_report)
        pairs = issue_pairs(report)
        expected = [
            ("TYPE_MISMATCH", "count"),
            ("TYPE_MISMATCH", "enabled"),
        ]
        must(
            sorted(pairs) == sorted(expected),
            f"boolean/integer distinction failed: got {pairs!r}",
        )
        must(
            report["checks"]["type_mismatch"] == 2,
            "type_mismatch count should be 2",
        )


def test_issue_sorting_and_counts(workspace):
    schema = {
        "type": "object",
        "required": ["req"],
        "properties": {
            "a": {"type": "integer"},
            "b": {"type": "integer"},
            "req": {"type": "string"},
            "secret": {"type": "string"},
        },
        "secret_keys": ["secret"],
    }
    base = {
        "a": "wrong",
        "b": "also-wrong",
        "secret": "plain",
        "zeta": 1,
    }

    with tempfile.TemporaryDirectory(prefix="cr_sorting_") as temp_dir:
        root, out_dir, _, _ = setup_case(temp_dir, base, {}, {}, schema)
        process, out_config, out_report = invoke(workspace, root, out_dir)
        report = validate_rejected(process, out_config, out_report)

        expected_pairs = sorted(
            [
                ("MISSING_REQUIRED", "req"),
                ("SECRET_LEAK", "secret"),
                ("TYPE_MISMATCH", "a"),
                ("TYPE_MISMATCH", "b"),
                ("UNKNOWN_KEY", "zeta"),
            ]
        )
        got_pairs = sorted(issue_pairs(report))
        must(
            got_pairs == expected_pairs,
            f"combined issue set mismatch: got {got_pairs!r}, "
            f"expected {expected_pairs!r}",
        )
        must(
            report["checks"] == {
                "missing_required": 1,
                "type_mismatch": 2,
                "unknown_key": 1,
                "secret_leak": 1,
            },
            f"checks mismatch: {report['checks']!r}",
        )
        must(
            report["summary"]["issue_count"] == 5,
            "issue_count should be 5",
        )


def run_invalid_attempt(workspace, mutator):
    with tempfile.TemporaryDirectory(prefix="cr_invalid_") as temp_dir:
        root, out_dir, _, _ = setup_case(
            temp_dir,
            base={},
            region={},
            env={},
            schema=minimal_schema(),
        )
        mutator(root)
        process, out_config, out_report = invoke(workspace, root, out_dir)
        must(
            process.returncode == 2,
            f"expected exit code 2, got {process.returncode}; "
            f"stderr={process.stderr[:1000]!r}",
        )
        must(
            (process.stderr or "").startswith("INVALID_INPUT:"),
            f"stderr must start with INVALID_INPUT:, got {process.stderr!r}",
        )
        must(
            not out_config.exists(),
            f"config output must not exist on invalid input: {out_config}",
        )
        must(
            not out_report.exists(),
            f"report output must not exist on invalid input: {out_report}",
        )


def test_invalid_base_json(workspace):
    run_invalid_attempt(
        workspace,
        lambda root: write_raw(root / "base.json", "{ this is not json"),
    )


def test_invalid_region_json(workspace):
    run_invalid_attempt(
        workspace,
        lambda root: write_raw(
            root / "regions" / f"{REGION}.json", "{ broken region json"
        ),
    )


def test_invalid_env_json(workspace):
    run_invalid_attempt(
        workspace,
        lambda root: write_raw(
            root / "envs" / f"{ENV}.json", "{ broken env json"
        ),
    )


def test_invalid_schema_json(workspace):
    run_invalid_attempt(
        workspace,
        lambda root: write_raw(root / "schema.json", "{ broken schema json"),
    )


def test_invalid_schema_type(workspace):
    def mutate(root):
        schema = {
            "type": "object",
            "properties": {
                "x": {"type": "not-a-supported-type"},
            },
        }
        write_json(root / "schema.json", schema)
        write_json(root / "base.json", {"x": "value"})

    run_invalid_attempt(workspace, mutate)


def test_missing_region_file(workspace):
    def mutate(root):
        path = root / "regions" / f"{REGION}.json"
        if path.exists():
            path.unlink()

    run_invalid_attempt(workspace, mutate)


def test_missing_env_file(workspace):
    def mutate(root):
        path = root / "envs" / f"{ENV}.json"
        if path.exists():
            path.unlink()

    run_invalid_attempt(workspace, mutate)


def run_test(name, function, *args):
    try:
        function(*args)
    except AssertionError as exc:
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {exc}")
    except Exception as exc:
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {type(exc).__name__}: {exc}")
    else:
        CHECKS.append({"name": name, "pass": True})


def main():
    if len(sys.argv) != 2:
        CHECKS.append({"name": "cli_arguments", "pass": False})
        FAILURES.append(
            "cli_arguments: usage is python3 check.py <workspace_dir>"
        )
        return 1

    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        CHECKS.append({"name": "workspace_directory", "pass": False})
        FAILURES.append(f"workspace_directory: not a directory: {workspace}")
        return 1

    tests = [
        ("positive_three_layer_merge", test_positive_three_layer_merge),
        ("array_replacement", test_array_replacement),
        ("array_item_type_mismatch", test_array_item_type_mismatch),
        ("secret_leak_string_and_integer", test_secret_leak_string_and_integer),
        (
            "secret_key_matching_and_allowed_references",
            test_secret_key_matching_and_allowed_references,
        ),
        ("missing_required", test_missing_required),
        ("type_mismatch_integer", test_type_mismatch_integer),
        ("unknown_key", test_unknown_key),
        (
            "strict_integer_boolean_distinction",
            test_strict_integer_boolean_distinction,
        ),
        ("issue_sorting_and_counts", test_issue_sorting_and_counts),
        ("invalid_base_json", test_invalid_base_json),
        ("invalid_region_json", test_invalid_region_json),
        ("invalid_env_json", test_invalid_env_json),
        ("invalid_schema_json", test_invalid_schema_json),
        ("invalid_schema_type", test_invalid_schema_type),
        ("missing_region_file", test_missing_region_file),
        ("missing_env_file", test_missing_env_file),
    ]

    for name, function in tests:
        run_test(name, function, workspace)

    overall_pass = (
        len(CHECKS) > 0
        and len(FAILURES) == 0
        and all(item["pass"] for item in CHECKS)
    )
    result = {
        "pass": overall_pass,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    return 0 if overall_pass else 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:
        CHECKS.append({"name": "check_harness", "pass": False})
        FAILURES.append(f"check_harness: {type(exc).__name__}: {exc}")
        result = {
            "pass": False,
            "checks": CHECKS,
            "failures": FAILURES,
        }
        print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
        exit_code = 1
    sys.exit(exit_code)
