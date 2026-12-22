#!/usr/bin/env python3
import copy
import csv
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

BASE_ACTUAL = {
    "alpha_score_total": 24.0,
    "zeta_customer_count": 3,
}

HEADER_RE = re.compile(r"^[0-9a-f]{64}$")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    return sha256_bytes(Path(path).read_bytes())


def list_files(root):
    root = Path(root)
    if not root.exists() or not root.is_dir():
        return []
    return sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file()
    )


def write_json(path, obj):
    Path(path).write_text(
        json.dumps(obj, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def is_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def close_number(a, b, tol=1e-8):
    return is_number(a) and is_number(b) and abs(float(a) - float(b)) <= tol


def collect_leaves(obj, path=()):
    result = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            result.extend(collect_leaves(value, path + (key,)))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            result.extend(collect_leaves(value, path + (index,)))
    else:
        result.append((path, obj))
    return result


def base_fixture():
    contract = {
        "tables": {
            "orders": {
                "columns": [
                    {"name": "id", "type": "INTEGER", "nullable": False, "pk": True},
                    {"name": "customer_id", "type": "INTEGER", "nullable": False, "pk": False},
                    {"name": "amount", "type": "REAL", "nullable": False, "pk": False},
                    {"name": "note", "type": "TEXT", "nullable": True, "pk": False},
                ],
                "foreign_keys": [
                    {
                        "column": "customer_id",
                        "ref_table": "customers",
                        "ref_column": "id",
                    }
                ],
                "row_min": 2,
            },
            "customers": {
                "columns": [
                    {"name": "id", "type": "INTEGER", "nullable": False, "pk": True},
                    {"name": "name", "type": "TEXT", "nullable": False, "pk": False},
                    {"name": "tier", "type": "TEXT", "nullable": True, "pk": False},
                    {"name": "score", "type": "REAL", "nullable": False, "pk": False},
                ],
                "row_min": 2,
            },
            "daily_sales": {
                "columns": [
                    {"name": "sale_date", "type": "TEXT", "nullable": False, "pk": True},
                    {"name": "region", "type": "TEXT", "nullable": False, "pk": True},
                    {"name": "units", "type": "INTEGER", "nullable": False, "pk": False},
                    {"name": "revenue", "type": "REAL", "nullable": False, "pk": False},
                ],
                "row_min": 3,
            },
        }
    }

    metrics = {
        "definitions": {
            "zeta_customer_count": "SELECT COUNT(*) FROM customers",
            "alpha_score_total": "SELECT SUM(score) FROM customers",
        },
        "expected": {
            "zeta_customer_count": 3,
            "alpha_score_total": 24.0,
        },
    }

    rows = {
        "customers": [
            {"id": 2, "name": "Acme, Inc.", "tier": "gold", "score": 9.5},
            {"id": 1, "name": "Ada", "tier": "", "score": 10.25},
            {"id": 10, "name": 'Bob "B"', "tier": "silver", "score": 4.25},
        ],
        "orders": [
            {"id": 10, "customer_id": 1, "amount": 20.75, "note": "bulk"},
            {"id": 2, "customer_id": 2, "amount": 10.5, "note": "gift"},
            {"id": 1, "customer_id": 10, "amount": 5.25, "note": ""},
        ],
        "daily_sales": [
            {
                "sale_date": "2024-01-02",
                "region": "east",
                "units": 4,
                "revenue": 12.5,
            },
            {
                "sale_date": "2024-01-01",
                "region": "west",
                "units": 2,
                "revenue": 3.75,
            },
            {
                "sale_date": "2024-01-01",
                "region": "east",
                "units": 5,
                "revenue": 15.25,
            },
        ],
    }

    headers = {
        "customers": ["name", "score", "id", "tier"],
        "orders": ["amount", "id", "note", "customer_id"],
        "daily_sales": ["region", "revenue", "sale_date", "units"],
    }

    return contract, metrics, rows, headers


def write_fixture(root, contract, metrics, rows, headers=None, missing_tables=()):
    root = Path(root)
    tables_dir = root / "tables"
    tables_dir.mkdir(parents=True, exist_ok=True)
    write_json(root / "contract.json", contract)
    write_json(root / "metrics.json", metrics)

    missing = set(missing_tables)
    for table_name, table_contract in contract.get("tables", {}).items():
        if table_name in missing:
            continue
        if headers and table_name in headers:
            fieldnames = list(headers[table_name])
        else:
            fieldnames = [c["name"] for c in table_contract["columns"]]

        table_rows = rows.get(table_name, [])
        with (tables_dir / f"{table_name}.csv").open(
            "w", encoding="utf-8", newline=""
        ) as fh:
            writer = csv.writer(fh, lineterminator="\n")
            writer.writerow(fieldnames)
            for row in table_rows:
                values = []
                for col in fieldnames:
                    value = row.get(col, "")
                    if value is None:
                        value = ""
                    values.append(value)
                writer.writerow(values)


def run_build(workspace, input_dir, out_dir):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [
        sys.executable,
        "-m",
        "data_product",
        "build",
        "--input",
        str(input_dir),
        "--out",
        str(out_dir),
    ]
    try:
        return subprocess.run(
            cmd,
            cwd=str(workspace),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            cmd, 124, b"", b"TIMEOUT: command exceeded 60 seconds"
        )
    except OSError as exc:
        return subprocess.CompletedProcess(
            cmd, 127, b"", f"OSERROR: {exc}".encode("utf-8", "replace")
        )


def parse_cell(value, declared_type):
    if value is None or value == "":
        return None
    if declared_type == "TEXT":
        return str(value)
    if declared_type == "INTEGER":
        return int(str(value).strip())
    if declared_type == "REAL":
        return float(str(value).strip())
    raise AssertionError(f"unknown declared type {declared_type!r}")


def cell_equal(left, right):
    if isinstance(left, float) or isinstance(right, float):
        if not (is_number(left) and is_number(right)):
            return False
        return abs(float(left) - float(right)) <= 1e-9
    return left == right


def expected_sorted_rows(table_contract, rows):
    columns = table_contract["columns"]
    pk_columns = [c for c in columns if c["pk"]]
    if not pk_columns:
        return list(rows)

    def key(row):
        values = []
        for col in pk_columns:
            parsed = parse_cell(row.get(col["name"], ""), col["type"])
            values.append(parsed)
        return tuple(values)

    return sorted(rows, key=key)


def validate_output_tables(product, contract, rows):
    product = Path(product)
    tables_dir = product / "tables"
    for table_name in sorted(contract["tables"]):
        table_contract = contract["tables"][table_name]
        path = tables_dir / f"{table_name}.csv"
        assert path.is_file(), f"missing output table {path}"
        data = path.read_bytes()
        assert b"\r" not in data, f"{table_name}: CR found in output CSV"
        assert data.endswith(b"\n"), f"{table_name}: no final LF"
        assert not data.endswith(b"\n\n"), f"{table_name}: multiple final newlines"

        text = data.decode("utf-8")
        parsed_csv = list(csv.reader(io.StringIO(text)))
        assert parsed_csv, f"{table_name}: empty CSV"

        expected_header = [c["name"] for c in table_contract["columns"]]
        assert parsed_csv[0] == expected_header, (
            f"{table_name}: header {parsed_csv[0]!r} != {expected_header!r}"
        )

        output_rows = parsed_csv[1:]
        sorted_expected = expected_sorted_rows(
            table_contract, rows.get(table_name, [])
        )
        assert len(output_rows) == len(sorted_expected), (
            f"{table_name}: row count {len(output_rows)} != {len(sorted_expected)}"
        )

        for row_index, (out_row, expected_row) in enumerate(
            zip(output_rows, sorted_expected)
        ):
            assert len(out_row) == len(expected_header), (
                f"{table_name}: row {row_index} has wrong field count"
            )
            for col, raw_value in zip(table_contract["columns"], out_row):
                parsed_output = parse_cell(raw_value, col["type"])
                parsed_expected = parse_cell(
                    expected_row.get(col["name"], ""), col["type"]
                )
                assert cell_equal(parsed_output, parsed_expected), (
                    f"{table_name}: row {row_index}, column {col['name']}: "
                    f"{parsed_output!r} != {parsed_expected!r}"
                )


def validate_minimal_quoting(product):
    path = Path(product) / "tables" / "customers.csv"
    data = path.read_bytes()
    assert data.startswith(b"id,name,tier,score\n"), (
        "customers.csv header is not unquoted in contract order"
    )
    assert b'"Ada"' not in data, "unnecessary quotes around simple TEXT field"
    assert b'"gold"' not in data, "unnecessary quotes around simple TEXT field"
    assert b'"Acme, Inc."' in data, "comma-containing field not minimally quoted"
    assert b'"Bob ""B"""' in data, "quote-containing field not correctly quoted"


def validate_metrics_json(product):
    path = Path(product) / "metrics.json"
    obj = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(obj, dict), "metrics.json must contain an object"
    keys = list(obj.keys())
    assert keys == sorted(keys), f"metrics.json keys not sorted: {keys!r}"
    assert set(keys) == set(BASE_ACTUAL), (
        f"metrics.json keys {keys!r} != {sorted(BASE_ACTUAL)!r}"
    )
    for name, actual in BASE_ACTUAL.items():
        assert is_number(obj[name]), f"metric {name} is not numeric"
        assert close_number(obj[name], actual), (
            f"metric {name}: {obj[name]!r} != {actual!r}"
        )


def validate_data_card_tables(product, input_dir, contract, rows):
    product = Path(product)
    input_dir = Path(input_dir)
    card = json.loads((product / "data_card.json").read_text(encoding="utf-8"))
    assert isinstance(card, dict), "data_card.json must contain an object"
    assert "tables" in card, "data_card missing tables"

    tables = card["tables"]
    assert isinstance(tables, list), "data_card.tables must be a list"

    expected_names = sorted(contract["tables"].keys())
    actual_names = [item.get("name") for item in tables if isinstance(item, dict)]
    assert actual_names == expected_names, (
        f"data_card table order/names {actual_names!r} != {expected_names!r}"
    )

    for item in tables:
        name = item["name"]
        table_contract = contract["tables"][name]
        table_path = product / "tables" / f"{name}.csv"

        assert "row_count" in item, f"data_card {name} missing row_count"
        assert item["row_count"] == len(rows.get(name, [])), (
            f"data_card {name} row_count mismatch"
        )

        assert "columns" in item and isinstance(item["columns"], list), (
            f"data_card {name} columns missing or not a list"
        )
        assert len(item["columns"]) == len(table_contract["columns"]), (
            f"data_card {name} column count mismatch"
        )
        for actual_col, expected_col in zip(
            item["columns"], table_contract["columns"]
        ):
            assert isinstance(actual_col, dict), f"data_card {name} bad column entry"
            for key in ("name", "type", "nullable", "pk"):
                assert key in actual_col, (
                    f"data_card {name} column missing {key}"
                )
                assert actual_col[key] == expected_col[key], (
                    f"data_card {name} column {expected_col['name']} key {key}: "
                    f"{actual_col[key]!r} != {expected_col[key]!r}"
                )

        assert "sha256" in item, f"data_card {name} missing sha256"
        assert item["sha256"] == sha256_file(table_path), (
            f"data_card {name} sha256 does not match packaged table"
        )

    assert "metrics" in card, "data_card missing metrics"
    metric_leaves = collect_leaves(card["metrics"])
    metric_strings = [
        value for _, value in metric_leaves if isinstance(value, str)
    ]
    metric_numbers = [
        value for _, value in metric_leaves if is_number(value)
    ]

    definitions = {
        "alpha_score_total": "SELECT SUM(score) FROM customers",
        "zeta_customer_count": "SELECT COUNT(*) FROM customers",
    }
    for name, sql in definitions.items():
        assert sql in metric_strings, (
            f"data_card.metrics does not contain definition for {name}"
        )
    for name, actual in BASE_ACTUAL.items():
        assert any(close_number(value, actual) for value in metric_numbers), (
            f"data_card.metrics does not contain recomputed value for {name}"
        )

    assert "generated_from" in card, "data_card missing generated_from"
    contract_hash = sha256_file(input_dir / "contract.json")
    metrics_hash = sha256_file(input_dir / "metrics.json")
    gf = card["generated_from"]
    gf_serialized = json.dumps(gf, ensure_ascii=False, sort_keys=True)
    assert contract_hash in gf_serialized, (
        "data_card.generated_from does not contain contract.json sha256"
    )
    assert metrics_hash in gf_serialized, (
        "data_card.generated_from does not contain metrics.json sha256"
    )

    for path_parts, value in collect_leaves(gf):
        if not isinstance(value, str) or not HEADER_RE.fullmatch(value):
            continue
        joined = " ".join(str(x) for x in path_parts).lower()
        if "contract" in joined:
            assert value == contract_hash, (
                "data_card.generated_from contract hash is incorrect"
            )
        if "metrics" in joined:
            assert value == metrics_hash, (
                "data_card.generated_from metrics hash is incorrect"
            )


def assert_sorted_entries(items, fields, description):
    assert isinstance(items, list), f"{description} must be a list"
    previous = None
    for index, item in enumerate(items):
        assert isinstance(item, dict), f"{description}[{index}] must be an object"
        for field in fields:
            assert field in item, f"{description}[{index}] missing {field}"
        key = tuple(
            "" if item[field] is None else str(item[field])
            for field in fields
        )
        if previous is not None:
            assert previous <= key, (
                f"{description} not sorted at index {index}: {previous!r} > {key!r}"
            )
        previous = key


def validate_manifest(product, contract):
    product = Path(product)
    expected_files = sorted(
        [
            "data_card.json",
            "manifest.json",
            "metrics.json",
            "quality-report.json",
        ]
        + [f"tables/{name}.csv" for name in contract["tables"]]
    )
    actual_files = list_files(product)
    assert actual_files == expected_files, (
        f"product file set {actual_files!r} != {expected_files!r}"
    )

    manifest = json.loads(
        (product / "manifest.json").read_text(encoding="utf-8")
    )
    assert isinstance(manifest, dict), "manifest must be an object"
    assert "files" in manifest and isinstance(manifest["files"], list), (
        "manifest.files missing or not a list"
    )
    entries = manifest["files"]

    entry_paths = [entry.get("path") for entry in entries if isinstance(entry, dict)]
    assert entry_paths == sorted(entry_paths), "manifest.files paths not sorted"

    expected_manifest_paths = sorted(
        p for p in expected_files if p != "manifest.json"
    )
    assert entry_paths == expected_manifest_paths, (
        f"manifest paths {entry_paths!r} != {expected_manifest_paths!r}"
    )

    for entry in entries:
        assert isinstance(entry, dict), "manifest entry must be an object"
        for key in ("path", "sha256", "size"):
            assert key in entry, f"manifest entry missing {key}"
        file_path = product / entry["path"]
        data = file_path.read_bytes()
        assert is_number(entry["size"]) and int(entry["size"]) == len(data), (
            f"manifest size mismatch for {entry['path']}"
        )
        assert entry["sha256"] == sha256_bytes(data), (
            f"manifest sha256 mismatch for {entry['path']}"
        )

    lines = [f"{entry['path']}:{entry['sha256']}" for entry in entries]
    base = "\n".join(lines)
    candidates = {
        sha256_bytes(base.encode("utf-8")),
        sha256_bytes((base + "\n").encode("utf-8")),
        sha256_bytes("\r\n".join(lines).encode("utf-8")),
        sha256_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8")),
    }
    assert "bundle_sha256" in manifest, "manifest missing bundle_sha256"
    assert manifest["bundle_sha256"] in candidates, (
        f"manifest bundle_sha256 {manifest['bundle_sha256']!r} cannot be recomputed"
    )


def validate_quality_report_valid(product, contract, rows):
    product = Path(product)
    report = json.loads(
        (product / "quality-report.json").read_text(encoding="utf-8")
    )
    assert isinstance(report, dict), "quality-report must be an object"
    for key in ("accepted", "checks", "metrics", "issues", "summary"):
        assert key in report, f"quality-report missing {key}"

    assert report["accepted"] is True, "quality-report accepted is not true"

    checks = report["checks"]
    assert isinstance(checks, list) and checks, "quality-report checks is empty"
    assert_sorted_entries(checks, ("code", "table", "detail"), "quality checks")
    for index, check in enumerate(checks):
        assert "passed" in check, f"quality checks[{index}] missing passed"
        assert check["passed"] is True, f"quality check failed: {check!r}"

    issues = report["issues"]
    assert issues == [], f"valid run reported issues: {issues!r}"

    metric_entries = report["metrics"]
    assert isinstance(metric_entries, list), "quality-report metrics must be a list"
    metric_names = [
        item.get("name") for item in metric_entries if isinstance(item, dict)
    ]
    assert metric_names == sorted(metric_names), "quality-report metrics not sorted"
    assert metric_names == sorted(BASE_ACTUAL), (
        f"quality-report metric names {metric_names!r} mismatch"
    )

    by_name = {item["name"]: item for item in metric_entries}
    for name, actual in BASE_ACTUAL.items():
        item = by_name[name]
        for key in ("name", "actual", "expected", "passed"):
            assert key in item, f"quality metric {name} missing {key}"
        assert close_number(item["actual"], actual), (
            f"quality metric {name} actual mismatch: {item['actual']!r}"
        )
        assert close_number(
            item["expected"], BASE_ACTUAL[name]
        ), f"quality metric {name} expected mismatch"
        assert item["passed"] is True, f"quality metric {name} not passed"

    summary = report["summary"]
    assert isinstance(summary, dict), "quality-report summary must be an object"
    for key in ("table_count", "total_rows", "issue_count"):
        assert key in summary, f"quality-report summary missing {key}"
    assert summary["table_count"] == len(contract["tables"]), (
        f"summary table_count {summary['table_count']!r} mismatch"
    )
    expected_total_rows = sum(len(v) for v in rows.values())
    assert summary["total_rows"] == expected_total_rows, (
        f"summary total_rows {summary['total_rows']!r} != {expected_total_rows}"
    )
    assert summary["issue_count"] == 0, (
        f"summary issue_count {summary['issue_count']!r} != 0"
    )


def validate_blocking_failure(
    out_dir,
    expected_code,
    expected_table=None,
    expected_metric=None,
    expected_metric_passed=None,
):
    out_dir = Path(out_dir)
    files = list_files(out_dir)
    assert files == ["quality-report.json"], (
        f"blocking failure product files {files!r} != ['quality-report.json']"
    )

    report = json.loads(
        (out_dir / "quality-report.json").read_text(encoding="utf-8")
    )
    assert isinstance(report, dict), "quality-report must be an object"
    for key in ("accepted", "checks", "metrics", "issues", "summary"):
        assert key in report, f"quality-report missing {key}"

    assert report["accepted"] is False, "blocking failure accepted is not false"

    issues = report["issues"]
    assert_sorted_entries(issues, ("code", "table", "detail"), "quality issues")
    matching = [item for item in issues if item["code"] == expected_code]
    assert matching, (
        f"expected issue {expected_code!r}, got "
        f"{[item['code'] for item in issues]!r}"
    )
    if expected_table is not None:
        assert any(item["table"] == expected_table for item in matching), (
            f"issue {expected_code} has wrong table: {matching!r}"
        )

    checks = report["checks"]
    assert_sorted_entries(checks, ("code", "table", "detail"), "quality checks")

    metric_entries = report["metrics"]
    assert_sorted_entries(metric_entries, ("name",), "quality metrics")

    if expected_metric is not None:
        metric_matches = [
            item for item in metric_entries if item.get("name") == expected_metric
        ]
        assert metric_matches, (
            f"quality-report metrics missing failing metric {expected_metric}"
        )
        if expected_metric_passed is not None:
            assert any(
                item.get("passed") is expected_metric_passed
                for item in metric_matches
            ), (
                f"metric {expected_metric} passed flag != "
                f"{expected_metric_passed!r}: {metric_matches!r}"
            )

    summary = report["summary"]
    assert isinstance(summary, dict), "quality-report summary must be an object"
    for key in ("table_count", "total_rows", "issue_count"):
        assert key in summary, f"quality-report summary missing {key}"
    assert summary["issue_count"] == len(issues), (
        f"summary issue_count {summary['issue_count']!r} != {len(issues)}"
    )


def validate_invalid_input(proc, out_dir):
    assert proc.returncode == 2, (
        f"expected exit code 2, got {proc.returncode}; "
        f"stderr={proc.stderr.decode('utf-8', 'replace')[:500]!r}"
    )
    stderr = proc.stderr.decode("utf-8", "replace")
    assert stderr.startswith("INVALID_INPUT:"), (
        f"stderr does not start with INVALID_INPUT:: {stderr[:500]!r}"
    )
    files = list_files(out_dir)
    assert files == [], f"invalid input wrote files: {files!r}"


def main():
    checks = []
    failures = []

    def record(name, passed, detail=""):
        checks.append({"name": name, "pass": bool(passed)})
        if not passed:
            failures.append(name + (": " + detail if detail else ""))

    def run_check(name, func):
        try:
            func()
        except Exception as exc:
            record(name, False, f"{type(exc).__name__}: {exc}"[:1200])
        else:
            record(name, True)

    if len(sys.argv) < 2:
        record("cli_argument", False, "workspace_dir argument is required")
        result = {
            "pass": False,
            "checks": checks,
            "failures": failures,
        }
        print(json.dumps(result, ensure_ascii=False))
        return 1

    workspace = Path(sys.argv[1]).resolve()

    with tempfile.TemporaryDirectory(prefix="data_product_check_") as temp_name:
        temp_root = Path(temp_name)

        # ------------------------------------------------------------------
        # Positive case
        # ------------------------------------------------------------------
        contract, metrics, rows, headers = base_fixture()
        valid_input = temp_root / "valid_input"
        out1 = temp_root / "valid_product_1"
        out2 = temp_root / "valid_product_2"
        write_fixture(valid_input, contract, metrics, rows, headers)

        proc1 = run_build(workspace, valid_input, out1)

        run_check(
            "valid_build_exit_code_0",
            lambda: (_ for _ in ()).throw(
                AssertionError(
                    f"exit={proc1.returncode}, stderr="
                    f"{proc1.stderr.decode('utf-8', 'replace')[:800]!r}"
                )
            )
            if proc1.returncode != 0
            else None,
        )

        run_check(
            "valid_output_csv_order_lf_and_values",
            lambda: validate_output_tables(out1, contract, rows),
        )
        run_check(
            "valid_output_csv_minimal_quoting",
            lambda: validate_minimal_quoting(out1),
        )
        run_check(
            "valid_metrics_json_recomputed_and_sorted",
            lambda: validate_metrics_json(out1),
        )
        run_check(
            "valid_data_card_tables_hashes_and_columns",
            lambda: validate_data_card_tables(
                out1, valid_input, contract, rows
            ),
        )
        run_check(
            "valid_manifest_hashes_sizes_and_bundle",
            lambda: validate_manifest(out1, contract),
        )
        run_check(
            "valid_quality_report_accepted_all_passed_and_summary",
            lambda: validate_quality_report_valid(out1, contract, rows),
        )

        def check_fresh_repeat():
            proc2 = run_build(workspace, valid_input, out2)
            assert proc2.returncode == 0, (
                f"second valid build exit={proc2.returncode}, stderr="
                f"{proc2.stderr.decode('utf-8', 'replace')[:800]!r}"
            )
            files1 = list_files(out1)
            files2 = list_files(out2)
            assert files1 == files2, (
                f"repeat file sets differ: {files1!r} != {files2!r}"
            )
            assert files1, "valid build produced no files"
            for rel in files1:
                b1 = (out1 / rel).read_bytes()
                b2 = (out2 / rel).read_bytes()
                assert b1 == b2, f"repeat output differs for {rel}"

        run_check("repeat_fresh_run_byte_identical", check_fresh_repeat)

        def check_same_out_repeat():
            before = {
                rel: (out1 / rel).read_bytes()
                for rel in list_files(out1)
            }
            assert before, "valid product has no files before repeat"
            proc_again = run_build(workspace, valid_input, out1)
            assert proc_again.returncode == 0, (
                f"same-output rebuild exit={proc_again.returncode}, stderr="
                f"{proc_again.stderr.decode('utf-8', 'replace')[:800]!r}"
            )
            after_files = list_files(out1)
            assert after_files == sorted(before.keys()), (
                f"same-output rebuild changed file set: "
                f"{after_files!r} != {sorted(before.keys())!r}"
            )
            for rel, old_data in before.items():
                assert (out1 / rel).read_bytes() == old_data, (
                    f"same-output rebuild changed bytes for {rel}"
                )

        run_check("repeat_same_output_byte_identical", check_same_out_repeat)

        # ------------------------------------------------------------------
        # Blocking quality failures
        # ------------------------------------------------------------------
        def run_blocking_case(
            case_name,
            mutate,
            expected_code,
            expected_table=None,
            missing_tables=(),
            expected_metric=None,
            expected_metric_passed=None,
        ):
            c, m, r, h = base_fixture()
            mutate(c, m, r, h)
            inp = temp_root / f"input_{case_name}"
            out = temp_root / f"out_{case_name}"
            write_fixture(
                inp,
                c,
                m,
                r,
                h,
                missing_tables=missing_tables,
            )
            proc = run_build(workspace, inp, out)

            def validate():
                assert proc.returncode == 1, (
                    f"expected exit 1, got {proc.returncode}; stderr="
                    f"{proc.stderr.decode('utf-8', 'replace')[:800]!r}"
                )
                validate_blocking_failure(
                    out,
                    expected_code,
                    expected_table=expected_table,
                    expected_metric=expected_metric,
                    expected_metric_passed=expected_metric_passed,
                )

            run_check(case_name, validate)

        def mutate_duplicate_pk(c, m, r, h):
            r["orders"].append(dict(r["orders"][0]))

        run_blocking_case(
            "blocking_pk_duplicate",
            mutate_duplicate_pk,
            "PK_VIOLATION",
            expected_table="orders",
        )

        def mutate_null_nonnullable(c, m, r, h):
            r["orders"][0]["amount"] = ""

        run_blocking_case(
            "blocking_null_violation",
            mutate_null_nonnullable,
            "NULL_VIOLATION",
            expected_table="orders",
        )

        def mutate_pk_empty(c, m, r, h):
            r["orders"][0]["id"] = ""

        run_blocking_case(
            "blocking_primary_key_null",
            mutate_pk_empty,
            "NULL_VIOLATION",
            expected_table="orders",
        )

        def mutate_fk_dangling(c, m, r, h):
            r["orders"][0]["customer_id"] = 999

        run_blocking_case(
            "blocking_fk_violation",
            mutate_fk_dangling,
            "FK_VIOLATION",
            expected_table="orders",
        )

        def mutate_row_min(c, m, r, h):
            r["daily_sales"] = r["daily_sales"][:2]

        run_blocking_case(
            "blocking_row_count_too_low",
            mutate_row_min,
            "ROW_COUNT_TOO_LOW",
            expected_table="daily_sales",
        )

        def mutate_type_real(c, m, r, h):
            r["orders"][0]["amount"] = "not_a_real"

        run_blocking_case(
            "blocking_type_mismatch_real",
            mutate_type_real,
            "TYPE_MISMATCH",
            expected_table="orders",
        )

        def mutate_type_integer(c, m, r, h):
            r["orders"][0]["customer_id"] = "not_an_integer"

        run_blocking_case(
            "blocking_type_mismatch_integer",
            mutate_type_integer,
            "TYPE_MISMATCH",
            expected_table="orders",
        )

        def mutate_header_extra(c, m, r, h):
            h["orders"] = list(h["orders"]) + ["extra_column"]

        run_blocking_case(
            "blocking_header_extra_column",
            mutate_header_extra,
            "SCHEMA_MISMATCH",
            expected_table="orders",
        )

        def mutate_header_missing(c, m, r, h):
            h["orders"] = [name for name in h["orders"] if name != "note"]

        run_blocking_case(
            "blocking_header_missing_column",
            mutate_header_missing,
            "SCHEMA_MISMATCH",
            expected_table="orders",
        )

        run_blocking_case(
            "blocking_missing_table_csv",
            lambda c, m, r, h: None,
            "SCHEMA_MISMATCH",
            expected_table="orders",
            missing_tables=("orders",),
        )

        # Metric mismatch
        def mutate_metric_mismatch(c, m, r, h):
            m["expected"]["alpha_score_total"] = 24.000002

        run_blocking_case(
            "blocking_metric_mismatch",
            mutate_metric_mismatch,
            "METRIC_MISMATCH",
            expected_metric="alpha_score_total",
            expected_metric_passed=False,
        )

        # Metric SQL error
        def mutate_metric_sql_error(c, m, r, h):
            m["definitions"]["alpha_score_total"] = "THIS IS NOT VALID SQL"

        run_blocking_case(
            "blocking_metric_sql_error",
            mutate_metric_sql_error,
            "METRIC_ERROR",
            expected_metric="alpha_score_total",
            expected_metric_passed=False,
        )

        # Tolerance: error <= 1e-6 must not block, and output value is actual.
        def check_tolerance_below_threshold():
            c, m, r, h = base_fixture()
            m["expected"]["alpha_score_total"] = 24.0000005
            inp = temp_root / "input_metric_tolerance"
            out = temp_root / "out_metric_tolerance"
            write_fixture(inp, c, m, r, h)
            proc = run_build(workspace, inp, out)
            assert proc.returncode == 0, (
                f"expected exit 0 for |error| <= 1e-6, got {proc.returncode}; "
                f"stderr={proc.stderr.decode('utf-8', 'replace')[:800]!r}"
            )
            product_metrics = json.loads(
                (out / "metrics.json").read_text(encoding="utf-8")
            )
            assert close_number(
                product_metrics.get("alpha_score_total"), 24.0
            ), "metrics.json must contain recomputed actual, not expected value"
            report = json.loads(
                (out / "quality-report.json").read_text(encoding="utf-8")
            )
            assert report.get("accepted") is True
            entry = next(
                (
                    item
                    for item in report.get("metrics", [])
                    if item.get("name") == "alpha_score_total"
                ),
                None,
            )
            assert entry is not None
            assert close_number(entry.get("actual"), 24.0)
            assert close_number(entry.get("expected"), 24.0000005)
            assert entry.get("passed") is True

        run_check(
            "metric_error_at_most_1e_6_passes",
            check_tolerance_below_threshold,
        )

        # ------------------------------------------------------------------
        # Invalid input: exit 2, INVALID_INPUT:, no files
        # ------------------------------------------------------------------
        def run_invalid_case(case_name, modifier):
            c, m, r, h = base_fixture()
            inp = temp_root / f"input_{case_name}"
            out = temp_root / f"out_{case_name}"
            write_fixture(inp, c, m, r, h)
            modifier(inp)
            proc = run_build(workspace, inp, out)
            run_check(
                case_name,
                lambda: validate_invalid_input(proc, out),
            )

        def damage_contract(inp):
            (inp / "contract.json").write_bytes(b"{broken json")

        run_invalid_case("invalid_contract_json_syntax", damage_contract)

        def contract_missing_tables(inp):
            write_json(inp / "contract.json", {"other": {}})

        run_invalid_case(
            "invalid_contract_missing_tables",
            contract_missing_tables,
        )

        def damage_metrics(inp):
            (inp / "metrics.json").write_bytes(b"[not valid json")

        run_invalid_case("invalid_metrics_json_syntax", damage_metrics)

        def metrics_missing_definitions(inp):
            write_json(inp / "metrics.json", {"expected": {}})

        run_invalid_case(
            "invalid_metrics_missing_definitions",
            metrics_missing_definitions,
        )

        def metrics_missing_expected(inp):
            write_json(
                inp / "metrics.json",
                {
                    "definitions": {
                        "x": "SELECT 1",
                    }
                },
            )

        run_invalid_case(
            "invalid_metrics_missing_expected",
            metrics_missing_expected,
        )

    result = {
        "pass": len(failures) == 0,
        "checks": checks,
        "failures": failures,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:
        fallback = {
            "pass": False,
            "checks": [],
            "failures": [f"uncaught checker exception: {type(exc).__name__}: {exc}"],
        }
        print(json.dumps(fallback, ensure_ascii=False))
        exit_code = 1
    sys.exit(exit_code)
