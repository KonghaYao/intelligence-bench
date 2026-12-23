import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CHECKS = []
FAILURES = []
WORKSPACE = None

EXPECTED_ORDER = ["a_init", "b_users", "c_orders", "d_audit"]

SCRIPT_META = {
    "a_init": {"team": "team-alpha", "depends_on": []},
    "b_users": {"team": "team-beta", "depends_on": ["a_init"]},
    "c_orders": {"team": "team-alpha", "depends_on": ["b_users"]},
    "d_audit": {"team": "team-beta", "depends_on": ["a_init"]},
}
MANIFEST_ORDER = ["c_orders", "d_audit", "a_init", "b_users"]

BASE_SQL = {
    "a_init": """CREATE TABLE teams (
    id INTEGER NOT NULL PRIMARY KEY,
    name TEXT NOT NULL
);
INSERT INTO teams (id, name) VALUES (1, 'alpha');""",
    "b_users": """CREATE TABLE users (
    id INTEGER NOT NULL PRIMARY KEY,
    team_id INTEGER NOT NULL,
    username TEXT NOT NULL UNIQUE
);
CREATE INDEX idx_users_team ON users(team_id);
INSERT INTO users (id, team_id, username) VALUES (10, 1, 'u10');
INSERT INTO users (id, team_id, username) VALUES (11, 1, 'u11');""",
    "c_orders": """CREATE TABLE orders (
    id INTEGER NOT NULL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    amount REAL NOT NULL
);
CREATE INDEX idx_orders_user ON orders(user_id);
INSERT INTO orders (id, user_id, amount) VALUES (100, 10, 100.25);
INSERT INTO orders (id, user_id, amount) VALUES (101, 11, 25.25);""",
    "d_audit": """CREATE TABLE audit (
    id INTEGER NOT NULL PRIMARY KEY,
    event TEXT NOT NULL,
    payload BLOB
);
CREATE INDEX idx_audit_event ON audit(event);
INSERT INTO audit (id, event, payload) VALUES (1, 'created', X'010203');""",
}

BASE_EXPECTED = {
    "tables": {
        "teams": {
            "columns": {
                "id": {"type": "INTEGER", "notnull": True, "pk": True},
                "name": {"type": "TEXT", "notnull": True, "pk": False},
            },
            "indexes": [],
        },
        "users": {
            "columns": {
                "id": {"type": "INTEGER", "notnull": True, "pk": True},
                "team_id": {"type": "INTEGER", "notnull": True, "pk": False},
                "username": {"type": "TEXT", "notnull": True, "pk": False},
            },
            "indexes": ["idx_users_team"],
        },
        "orders": {
            "columns": {
                "id": {"type": "INTEGER", "notnull": True, "pk": True},
                "user_id": {"type": "INTEGER", "notnull": True, "pk": False},
                "amount": {"type": "REAL", "notnull": True, "pk": False},
            },
            "indexes": ["idx_orders_user"],
        },
        "audit": {
            "columns": {
                "id": {"type": "INTEGER", "notnull": True, "pk": True},
                "event": {"type": "TEXT", "notnull": True, "pk": False},
                "payload": {"type": "BLOB", "notnull": False, "pk": False},
            },
            "indexes": ["idx_audit_event"],
        },
    }
}

BASE_INVARIANTS = [
    {
        "name": "team_count",
        "sql": "SELECT COUNT(*) FROM teams",
        "expect": 1,
    },
    {
        "name": "user_count",
        "sql": "SELECT COUNT(*) FROM users",
        "expect": 2,
    },
    {
        "name": "order_total",
        "sql": "SELECT SUM(amount) FROM orders",
        "expect": 125.5000005,
    },
    {
        "name": "joined_order_count",
        "sql": "SELECT COUNT(*) FROM orders o JOIN users u ON o.user_id = u.id WHERE u.team_id = 1",
        "expect": 2,
    },
    {
        "name": "audit_payload_length",
        "sql": "SELECT length(payload) FROM audit WHERE id = 1",
        "expect": 3,
    },
]


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def test_case(name, fn, temp_root):
    start = time.time()
    try:
        root = Path(temp_root) / name
        root.mkdir(parents=True, exist_ok=True)
        fn(build_base(root))
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:
        elapsed = time.time() - start
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(
            f"{name}: {type(exc).__name__}: {exc} (after {elapsed:.2f}s)"
        )


def write_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def write_text(path, text):
    write_bytes(path, text.encode("utf-8"))


def write_json(path, obj):
    write_text(
        path,
        json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False),
    )


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def build_base(root):
    migrations = root / "migrations"
    sql_dir = migrations / "sql"
    sql_dir.mkdir(parents=True, exist_ok=True)

    for sid, sql in BASE_SQL.items():
        write_bytes(sql_dir / f"{sid}.sql", sql.encode("utf-8"))

    scripts = []
    for sid in MANIFEST_ORDER:
        sql_path = sql_dir / f"{sid}.sql"
        scripts.append(
            {
                "id": sid,
                "team": SCRIPT_META[sid]["team"],
                "depends_on": list(SCRIPT_META[sid]["depends_on"]),
                "file": f"sql/{sid}.sql",
                "sha256": sha256_bytes(sql_path.read_bytes()),
            }
        )

    manifest_path = migrations / "manifest.json"
    expected_path = migrations / "expected_schema.json"
    invariants_path = migrations / "invariants.json"

    write_json(manifest_path, {"scripts": scripts})
    write_json(expected_path, copy.deepcopy(BASE_EXPECTED))
    write_json(invariants_path, copy.deepcopy(BASE_INVARIANTS))

    return {
        "root": root,
        "migrations": migrations,
        "sql_dir": sql_dir,
        "manifest": manifest_path,
        "expected": expected_path,
        "invariants": invariants_path,
    }


def load_manifest(fx):
    return read_json(fx["manifest"])


def save_manifest(fx, manifest):
    write_json(fx["manifest"], manifest)


def find_manifest_entry(manifest, sid):
    for entry in manifest.get("scripts", []):
        if entry.get("id") == sid:
            return entry
    raise AssertionError(f"fixture entry not found: {sid}")


def update_script_sql(fx, sid, new_sql):
    sql_path = fx["sql_dir"] / f"{sid}.sql"
    data = new_sql.encode("utf-8")
    write_bytes(sql_path, data)
    manifest = load_manifest(fx)
    entry = find_manifest_entry(manifest, sid)
    entry["sha256"] = sha256_bytes(data)
    save_manifest(fx, manifest)


def make_output(fx, label="out"):
    out_dir = fx["root"] / label
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / "final.sqlite", out_dir / "report.json"


def run_cli(fx, db_path, report_path):
    args = [
        sys.executable,
        "-m",
        "migration_accept",
        "apply",
        "--manifest",
        str(fx["manifest"]),
        "--expected",
        str(fx["expected"]),
        "--invariants",
        str(fx["invariants"]),
        "--db",
        str(db_path),
        "--report",
        str(report_path),
    ]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        args,
        cwd=str(WORKSPACE),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=20,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    return proc.returncode, stdout, stderr


def load_report(report_path):
    require(report_path.is_file(), f"report file missing: {report_path}")
    try:
        return json.loads(report_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise AssertionError(f"report is not valid JSON: {exc}")


def validate_report(report):
    require(isinstance(report, dict), "report root must be an object")

    required = {
        "accepted",
        "order",
        "scripts",
        "invariants",
        "issues",
        "summary",
    }
    missing = required - set(report)
    require(not missing, f"report missing keys: {sorted(missing)}")

    require(type(report["accepted"]) is bool, "accepted must be boolean")
    require(isinstance(report["order"], list), "order must be a list")
    require(all(isinstance(x, str) for x in report["order"]), "order must contain strings")

    require(isinstance(report["scripts"], list), "scripts must be a list")
    for idx, script in enumerate(report["scripts"]):
        require(isinstance(script, dict), f"scripts[{idx}] must be an object")
        for key in ("id", "status", "error"):
            require(key in script, f"scripts[{idx}] missing {key}")
        require(isinstance(script["id"], str), f"scripts[{idx}].id must be string")
        require(
            script["status"] in {"ok", "skipped", "failed"},
            f"scripts[{idx}] has invalid status: {script['status']}",
        )

    require(isinstance(report["invariants"], list), "invariants must be a list")
    for idx, inv in enumerate(report["invariants"]):
        require(isinstance(inv, dict), f"invariants[{idx}] must be an object")
        for key in ("name", "passed", "actual", "expected"):
            require(key in inv, f"invariants[{idx}] missing {key}")
        require(isinstance(inv["name"], str), f"invariants[{idx}].name must be string")
        require(type(inv["passed"]) is bool, f"invariants[{idx}].passed must be boolean")

    issues = report["issues"]
    require(isinstance(issues, list), "issues must be a list")
    triples = []
    for idx, issue in enumerate(issues):
        require(isinstance(issue, dict), f"issues[{idx}] must be an object")
        for key in ("code", "subject", "detail"):
            require(key in issue, f"issues[{idx}] missing {key}")
            require(
                isinstance(issue[key], str),
                f"issues[{idx}].{key} must be string",
            )
        triples.append((issue["code"], issue["subject"], issue["detail"]))

    require(triples == sorted(triples), "issues are not sorted by (code, subject, detail)")

    summary = report["summary"]
    require(isinstance(summary, dict), "summary must be an object")
    for key in ("script_count", "passed_script_count", "issue_count"):
        require(key in summary, f"summary missing {key}")
        require(type(summary[key]) is int, f"summary.{key} must be integer")

    require(
        summary["script_count"] == len(report["scripts"]),
        "summary.script_count does not match scripts length",
    )
    actual_passed = sum(1 for s in report["scripts"] if s["status"] == "ok")
    require(
        summary["passed_script_count"] == actual_passed,
        "summary.passed_script_count does not match ok scripts",
    )
    require(
        summary["issue_count"] == len(issues),
        "summary.issue_count does not match issues length",
    )
    require(
        report["accepted"] == (len(issues) == 0),
        "accepted is inconsistent with issues",
    )


def issue_codes(report):
    return [issue.get("code") for issue in report.get("issues", [])]


def has_issue(report, code):
    return code in issue_codes(report)


def require_only_report_in_output_dir(db_path, report_path):
    out_dir = db_path.parent
    require(out_dir == report_path.parent, "fixture output directories differ")
    names = sorted(p.name for p in out_dir.iterdir())
    require(
        names == [report_path.name],
        f"failure output directory should contain only report, got {names}",
    )


def require_empty_output_dir(db_path, report_path):
    out_dir = db_path.parent
    require(out_dir == report_path.parent, "fixture output directories differ")
    names = sorted(p.name for p in out_dir.iterdir())
    require(names == [], f"invalid-input output directory should be empty, got {names}")


def check_exit1_issue(fx, db_path, report_path, code):
    rc, stdout, stderr = run_cli(fx, db_path, report_path)
    require(rc == 1, f"expected exit 1, got {rc}; stderr={stderr[:500]!r}")
    require(report_path.is_file(), "report must be written on exit 1")
    require(not db_path.exists(), "db must not exist on exit 1")
    require_only_report_in_output_dir(db_path, report_path)

    report = load_report(report_path)
    validate_report(report)
    require(report["accepted"] is False, "accepted must be false on failure")
    require(has_issue(report, code), f"report missing issue code {code}")
    return report


def check_invalid_input(fx, db_path, report_path):
    rc, stdout, stderr = run_cli(fx, db_path, report_path)
    require(rc == 2, f"expected exit 2, got {rc}; stderr={stderr[:500]!r}")
    require(
        stderr.startswith("INVALID_INPUT:"),
        f"stderr must start with INVALID_INPUT:, got {stderr[:300]!r}",
    )
    require(not report_path.exists(), "report must not be written on invalid input")
    require(not db_path.exists(), "db must not be written on invalid input")
    require_empty_output_dir(db_path, report_path)


def verify_positive_db(db_path):
    require(db_path.is_file(), "successful run must create db file")

    conn = sqlite3.connect(str(db_path))
    try:
        all_tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        ]
        tables = {name for name in all_tables if not name.startswith("sqlite_")}
        require(
            tables == {"teams", "users", "orders", "audit"},
            f"unexpected table set: {sorted(tables)}",
        )

        all_indexes = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        ]
        indexes = {name for name in all_indexes if not name.startswith("sqlite_")}
        require(
            indexes == {"idx_users_team", "idx_orders_user", "idx_audit_event"},
            f"unexpected index set: {sorted(indexes)}",
        )

        team_count = conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0]
        require(team_count == 1, f"teams count is {team_count}, expected 1")

        user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        require(user_count == 2, f"users count is {user_count}, expected 2")

        total = conn.execute("SELECT SUM(amount) FROM orders").fetchone()[0]
        require(
            total is not None and abs(float(total) - 125.5) < 1e-9,
            f"orders total is {total}, expected 125.5",
        )

        payload_len = conn.execute(
            "SELECT length(payload) FROM audit WHERE id = 1"
        ).fetchone()[0]
        require(payload_len == 3, f"audit payload length is {payload_len}, expected 3")
    finally:
        conn.close()


def test_positive(fx):
    db_path, report_path = make_output(fx, "out_positive")
    rc, stdout, stderr = run_cli(fx, db_path, report_path)
    require(rc == 0, f"expected exit 0, got {rc}; stderr={stderr[:500]!r}")
    require(db_path.is_file(), "db file must exist")
    require(report_path.is_file(), "report file must exist")

    report = load_report(report_path)
    validate_report(report)

    require(report["accepted"] is True, "accepted must be true")
    require(report["order"] == EXPECTED_ORDER, f"wrong order: {report['order']}")
    require(len(report["scripts"]) == 4, "expected four script entries")
    require(
        {s["id"] for s in report["scripts"]}
        == {"a_init", "b_users", "c_orders", "d_audit"},
        "script ids mismatch",
    )
    require(
        all(s["status"] == "ok" for s in report["scripts"]),
        "all scripts must have status ok",
    )

    require(len(report["invariants"]) == len(BASE_INVARIANTS), "invariant count mismatch")
    expected_names = {item["name"] for item in BASE_INVARIANTS}
    require(
        {item["name"] for item in report["invariants"]} == expected_names,
        "invariant names mismatch",
    )
    require(
        all(item["passed"] is True for item in report["invariants"]),
        "all invariants must pass",
    )
    require(report["issues"] == [], "positive run must have no issues")
    require(report["summary"]["script_count"] == 4, "summary script_count must be 4")
    require(
        report["summary"]["passed_script_count"] == 4,
        "summary passed_script_count must be 4",
    )
    require(report["summary"]["issue_count"] == 0, "summary issue_count must be 0")

    verify_positive_db(db_path)


def test_report_deterministic(fx):
    db1, report1 = make_output(fx, "out_a")
    db2, report2 = make_output(fx, "out_b")

    rc1, _, stderr1 = run_cli(fx, db1, report1)
    require(rc1 == 0, f"first run failed: rc={rc1}, stderr={stderr1[:400]!r}")
    rc2, _, stderr2 = run_cli(fx, db2, report2)
    require(rc2 == 0, f"second run failed: rc={rc2}, stderr={stderr2[:400]!r}")

    b1 = report1.read_bytes()
    b2 = report2.read_bytes()
    require(b1 == b2, "report bytes differ between repeated runs at new paths")


def test_duplicate_id(fx):
    manifest = load_manifest(fx)
    manifest["scripts"].append(copy.deepcopy(manifest["scripts"][0]))
    save_manifest(fx, manifest)

    db_path, report_path = make_output(fx)
    check_exit1_issue(fx, db_path, report_path, "DUPLICATE_ID")


def test_checksum_mismatch(fx):
    manifest = load_manifest(fx)
    entry = find_manifest_entry(manifest, "b_users")
    entry["sha256"] = sha256_bytes(b"deliberately-wrong-content")
    save_manifest(fx, manifest)

    db_path, report_path = make_output(fx)
    check_exit1_issue(fx, db_path, report_path, "CHECKSUM_MISMATCH")


def test_unknown_dependency(fx):
    manifest = load_manifest(fx)
    entry = find_manifest_entry(manifest, "d_audit")
    entry["depends_on"].append("ghost_script")
    save_manifest(fx, manifest)

    db_path, report_path = make_output(fx)
    check_exit1_issue(fx, db_path, report_path, "UNKNOWN_DEPENDENCY")


def test_dependency_cycle(fx):
    manifest = load_manifest(fx)
    entry = find_manifest_entry(manifest, "a_init")
    entry["depends_on"] = ["d_audit"]
    save_manifest(fx, manifest)

    db_path, report_path = make_output(fx)
    check_exit1_issue(fx, db_path, report_path, "DEPENDENCY_CYCLE")


def test_missing_script(fx):
    manifest = load_manifest(fx)
    entry = find_manifest_entry(manifest, "d_audit")
    entry["file"] = "sql/this_file_does_not_exist.sql"
    save_manifest(fx, manifest)

    db_path, report_path = make_output(fx)
    check_exit1_issue(fx, db_path, report_path, "MISSING_SCRIPT")


def check_sql_error_case(fx):
    db_path, report_path = make_output(fx)
    report = check_exit1_issue(fx, db_path, report_path, "SQL_ERROR")

    failed = [
        s
        for s in report["scripts"]
        if s.get("id") == "c_orders" and s.get("status") == "failed"
    ]
    require(len(failed) == 1, f"c_orders must be reported failed, got {report['scripts']}")
    error_text = failed[0].get("error")
    require(
        isinstance(error_text, str) and error_text.strip(),
        "failed script must report non-empty error information",
    )

    sql_issues = [i for i in report["issues"] if i.get("code") == "SQL_ERROR"]
    require(sql_issues, "SQL_ERROR issue missing")
    require(
        any(i.get("detail", "").strip() for i in sql_issues),
        "SQL_ERROR issue detail must not be empty",
    )


def test_sql_syntax_error(fx):
    bad_sql = """CREATE TABLE orders (
    id INTEGER NOT NULL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    amount REAL NOT NULL
);
CREATE INDEX idx_orders_user ON orders(user_id);
INSERT INTO orders (id, user_id, amount) VALUES (100, 10, 100.25);
THIS IS NOT VALID SQL;"""
    update_script_sql(fx, "c_orders", bad_sql)
    check_sql_error_case(fx)


def test_sql_runtime_error_division_by_zero(fx):
    bad_sql = """CREATE TABLE orders (
    id INTEGER NOT NULL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    amount REAL NOT NULL
);
CREATE INDEX idx_orders_user ON orders(user_id);
INSERT INTO orders (id, user_id, amount) VALUES (100, 10, 1 / 0);"""
    update_script_sql(fx, "c_orders", bad_sql)
    check_sql_error_case(fx)


def test_schema_missing_column(fx):
    expected = read_json(fx["expected"])
    expected["tables"]["users"]["columns"].pop("username")
    write_json(fx["expected"], expected)

    db_path, report_path = make_output(fx)
    report = check_exit1_issue(fx, db_path, report_path, "SCHEMA_MISMATCH")
    issues = [i for i in report["issues"] if i["code"] == "SCHEMA_MISMATCH"]
    require(any(i["detail"].strip() for i in issues), "SCHEMA_MISMATCH needs explanation")


def test_schema_extra_index(fx):
    script = BASE_SQL["c_orders"] + "\nCREATE INDEX idx_orders_extra ON orders(amount);"
    update_script_sql(fx, "c_orders", script)

    db_path, report_path = make_output(fx)
    check_exit1_issue(fx, db_path, report_path, "SCHEMA_MISMATCH")


def test_schema_column_type(fx):
    expected = read_json(fx["expected"])
    expected["tables"]["users"]["columns"]["team_id"]["type"] = "TEXT"
    write_json(fx["expected"], expected)

    db_path, report_path = make_output(fx)
    check_exit1_issue(fx, db_path, report_path, "SCHEMA_MISMATCH")


def test_schema_notnull(fx):
    expected = read_json(fx["expected"])
    expected["tables"]["audit"]["columns"]["payload"]["notnull"] = True
    write_json(fx["expected"], expected)

    db_path, report_path = make_output(fx)
    check_exit1_issue(fx, db_path, report_path, "SCHEMA_MISMATCH")


def test_schema_primary_key(fx):
    expected = read_json(fx["expected"])
    expected["tables"]["teams"]["columns"]["id"]["pk"] = False
    write_json(fx["expected"], expected)

    db_path, report_path = make_output(fx)
    check_exit1_issue(fx, db_path, report_path, "SCHEMA_MISMATCH")


def test_schema_table_set(fx):
    expected = read_json(fx["expected"])
    expected["tables"].pop("audit")
    write_json(fx["expected"], expected)

    db_path, report_path = make_output(fx)
    check_exit1_issue(fx, db_path, report_path, "SCHEMA_MISMATCH")


def test_invariant_failed(fx):
    invariants = read_json(fx["invariants"])
    changed = False
    for item in invariants:
        if item.get("name") == "order_total":
            item["expect"] = 125.500002
            changed = True
    require(changed, "order_total invariant not found in fixture")
    write_json(fx["invariants"], invariants)

    db_path, report_path = make_output(fx)
    report = check_exit1_issue(fx, db_path, report_path, "INVARIANT_FAILED")

    entries = [i for i in report["invariants"] if i.get("name") == "order_total"]
    require(len(entries) == 1, "order_total invariant report entry missing")
    require(entries[0]["passed"] is False, "order_total invariant must be marked failed")
    require(
        entries[0]["expected"] == 125.500002,
        f"wrong reported expected value: {entries[0]['expected']}",
    )


def test_invalid_manifest_missing_scripts(fx):
    manifest = load_manifest(fx)
    manifest.pop("scripts")
    save_manifest(fx, manifest)

    db_path, report_path = make_output(fx)
    check_invalid_input(fx, db_path, report_path)


def test_invalid_manifest_json(fx):
    write_text(fx["manifest"], "{ this is not valid json")

    db_path, report_path = make_output(fx)
    check_invalid_input(fx, db_path, report_path)


def test_invalid_depends_on_type(fx):
    manifest = load_manifest(fx)
    entry = find_manifest_entry(manifest, "a_init")
    entry["depends_on"] = "a_init"
    save_manifest(fx, manifest)

    db_path, report_path = make_output(fx)
    check_invalid_input(fx, db_path, report_path)


def test_unreadable_sql_file(fx):
    path = fx["sql_dir"] / "d_audit.sql"
    path.unlink()
    path.mkdir()

    db_path, report_path = make_output(fx)
    check_invalid_input(fx, db_path, report_path)


def main():
    global WORKSPACE

    if len(sys.argv) < 2:
        CHECKS.append({"name": "argument_check", "pass": False})
        FAILURES.append("usage: python3 check.py <workspace_dir>")
        return 1

    WORKSPACE = Path(sys.argv[1]).resolve()
    if not WORKSPACE.is_dir():
        CHECKS.append({"name": "workspace_exists", "pass": False})
        FAILURES.append(f"workspace directory does not exist: {WORKSPACE}")
        return 1

    tests = [
        ("positive_full_contract", test_positive),
        ("report_byte_determinism", test_report_deterministic),
        ("duplicate_id_blocked", test_duplicate_id),
        ("checksum_mismatch_blocked", test_checksum_mismatch),
        ("unknown_dependency_blocked", test_unknown_dependency),
        ("dependency_cycle_blocked", test_dependency_cycle),
        ("missing_script_blocked", test_missing_script),
        ("sql_syntax_error_rollback", test_sql_syntax_error),
        ("sql_runtime_error_rollback", test_sql_runtime_error_division_by_zero),
        ("schema_missing_column", test_schema_missing_column),
        ("schema_extra_index", test_schema_extra_index),
        ("schema_column_type", test_schema_column_type),
        ("schema_notnull", test_schema_notnull),
        ("schema_primary_key", test_schema_primary_key),
        ("schema_table_set", test_schema_table_set),
        ("invariant_failure", test_invariant_failed),
        ("invalid_missing_scripts", test_invalid_manifest_missing_scripts),
        ("invalid_manifest_json", test_invalid_manifest_json),
        ("invalid_depends_on_type", test_invalid_depends_on_type),
        ("invalid_unreadable_sql", test_unreadable_sql_file),
    ]

    try:
        with tempfile.TemporaryDirectory(prefix="migration_accept_check_") as tmp:
            for name, fn in tests:
                test_case(name, fn, tmp)
    except Exception as exc:
        CHECKS.append({"name": "harness", "pass": False})
        FAILURES.append(f"harness: {type(exc).__name__}: {exc}")

    result = {
        "pass": len(FAILURES) == 0,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as outer_exc:
        CHECKS.append({"name": "outer_harness", "pass": False})
        FAILURES.append(f"outer harness: {type(outer_exc).__name__}: {outer_exc}")
        print(
            json.dumps(
                {"pass": False, "checks": CHECKS, "failures": FAILURES},
                ensure_ascii=False,
            )
        )
        exit_code = 1
    sys.exit(exit_code)
