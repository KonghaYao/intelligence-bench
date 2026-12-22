import sys
import os
import json
import subprocess
import tempfile
import sqlite3
import hashlib

CHECKS = []
FAILURES = []
WORKSPACE = None

ID1 = "001_create_users"
ID2 = "002_insert_user"
ID3 = "003_bad_verify"
ID4 = "004_after_bad"


def require(cond, message):
    if not cond:
        raise AssertionError(message)


def decode(data):
    return data.decode("utf-8", "replace")


def run_cli(migration_dir, db_path, command):
    env = os.environ.copy()
    env["PYTHONPATH"] = WORKSPACE
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [
        sys.executable,
        "-m",
        "migrate",
        command,
        "--dir",
        migration_dir,
        "--db",
        db_path,
    ]
    return subprocess.run(
        cmd,
        cwd=WORKSPACE,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )


def require_rc(proc, expected, label):
    require(
        proc.returncode == expected,
        "{}: expected exit code {}, got {}; stdout={!r}; stderr={!r}".format(
            label,
            expected,
            proc.returncode,
            decode(proc.stdout),
            decode(proc.stderr),
        ),
    )


def parse_json_stdout(proc, label):
    text = decode(proc.stdout).strip()
    require(text != "", "{}: stdout is empty; stderr={!r}".format(label, decode(proc.stderr)))
    try:
        value = json.loads(text)
    except Exception as exc:
        raise AssertionError(
            "{}: stdout is not valid JSON: {}; stdout={!r}".format(label, exc, text)
        )
    require(isinstance(value, dict), "{}: JSON root must be an object, got {!r}".format(label, value))
    return value


def require_string_list(value, label):
    require(isinstance(value, list), "{}: expected list, got {!r}".format(label, value))
    for item in value:
        require(isinstance(item, str), "{}: list item must be string, got {!r}".format(label, item))


def write_one_migration(migration_dir, migration):
    require(isinstance(migration, dict) and isinstance(migration.get("id"), str), "migration needs string id")
    os.makedirs(migration_dir, exist_ok=True)
    path = os.path.join(migration_dir, migration["id"] + ".json")
    data = json.dumps(migration, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(path, "wb") as handle:
        handle.write(data)
    return path


def setup_case(root, migrations, raw_files=None):
    migration_dir = os.path.join(root, "migrations")
    db_path = os.path.join(root, "app.db")
    os.makedirs(migration_dir, exist_ok=True)
    paths = {}
    for migration in migrations:
        path = write_one_migration(migration_dir, migration)
        paths[migration["id"]] = path
    if raw_files:
        for name, content in raw_files:
            path = os.path.join(migration_dir, name)
            with open(path, "wb") as handle:
                handle.write(content)
            paths[name] = path
    return migration_dir, db_path, paths


def migration_001():
    return {
        "id": ID1,
        "depends_on": [],
        "up": [
            "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL)",
            "CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
            "INSERT INTO app_meta (key, value) VALUES ('initialized', 'yes')",
        ],
        "verify": [
            {
                "sql": "SELECT COUNT(*) FROM app_meta WHERE key = 'initialized'",
                "expect": 1,
            }
        ],
    }


def migration_002():
    return {
        "id": ID2,
        "depends_on": [ID1],
        "up": ["INSERT INTO users (name) VALUES ('Alice')"],
        "verify": [
            {
                "sql": "SELECT COUNT(*) FROM users",
                "expect": 1,
            }
        ],
    }


def db_fetchall(db_path, sql, params=()):
    con = sqlite3.connect(db_path)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def db_execute(db_path, sql, params=()):
    con = sqlite3.connect(db_path)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


def table_exists(db_path, name):
    rows = db_fetchall(
        db_path,
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    )
    return len(rows) == 1


def sha256_file(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def assert_schema_table(db_path, expected_ids, paths):
    info_rows = db_fetchall(db_path, "PRAGMA table_info(schema_migrations)")
    require(info_rows, "schema_migrations table is missing")
    info = {row[1]: row for row in info_rows}
    require("id" in info, "schema_migrations.id column is missing")
    require("checksum" in info, "schema_migrations.checksum column is missing")
    id_row = info["id"]
    checksum_row = info["checksum"]
    require(str(id_row[2]).upper() == "TEXT", "schema_migrations.id must be TEXT")
    require(str(checksum_row[2]).upper() == "TEXT", "schema_migrations.checksum must be TEXT")
    require(int(id_row[5]) > 0, "schema_migrations.id must be primary key")
    require(int(checksum_row[3]) == 1, "schema_migrations.checksum must be NOT NULL")

    rows = db_fetchall(db_path, "SELECT id, checksum FROM schema_migrations")
    require(
        len(rows) == len(expected_ids),
        "schema_migrations row count: expected {}, got {}".format(len(expected_ids), len(rows)),
    )
    row_map = {row[0]: row[1] for row in rows}
    require(
        set(row_map.keys()) == set(expected_ids),
        "schema_migrations ids mismatch: expected {}, got {}".format(
            sorted(expected_ids), sorted(row_map.keys())
        ),
    )
    for migration_id in expected_ids:
        expected_checksum = sha256_file(paths[migration_id])
        actual_checksum = row_map[migration_id]
        require(
            isinstance(actual_checksum, str) and len(actual_checksum) == 64,
            "checksum for {} is not a 64-char SHA-256 hex string: {!r}".format(
                migration_id, actual_checksum
            ),
        )
        require(
            actual_checksum == expected_checksum,
            "checksum mismatch for {}: stored={!r}, file={!r}".format(
                migration_id, actual_checksum, expected_checksum
            ),
        )


def assert_plan(proc, expected_applied, expected_pending, label):
    require_rc(proc, 0, label)
    obj = parse_json_stdout(proc, label)
    require("applied" in obj, "{}: missing 'applied'".format(label))
    require("pending" in obj, "{}: missing 'pending'".format(label))
    require_string_list(obj["applied"], "{} applied".format(label))
    require_string_list(obj["pending"], "{} pending".format(label))
    require(
        obj["applied"] == expected_applied,
        "{}: applied expected {!r}, got {!r}".format(label, expected_applied, obj["applied"]),
    )
    require(
        obj["pending"] == expected_pending,
        "{}: pending expected {!r}, got {!r}".format(label, expected_pending, obj["pending"]),
    )
    return obj


def assert_apply_success(proc, expected_applied, expected_skipped, label):
    require_rc(proc, 0, label)
    obj = parse_json_stdout(proc, label)
    for key in ("status", "applied", "skipped", "failed_at"):
        require(key in obj, "{}: missing key {!r}".format(label, key))
    require(obj["status"] == "success", "{}: status must be 'success', got {!r}".format(label, obj["status"]))
    require_string_list(obj["applied"], "{} applied".format(label))
    require_string_list(obj["skipped"], "{} skipped".format(label))
    require(
        obj["applied"] == expected_applied,
        "{}: applied expected {!r}, got {!r}".format(label, expected_applied, obj["applied"]),
    )
    require(
        obj["skipped"] == expected_skipped,
        "{}: skipped expected {!r}, got {!r}".format(label, expected_skipped, obj["skipped"]),
    )
    require(obj["failed_at"] is None, "{}: failed_at must be null on success, got {!r}".format(label, obj["failed_at"]))
    return obj


def has_nonempty_error_info(obj):
    standard_keys = {"status", "applied", "skipped", "failed_at"}
    for key, value in obj.items():
        if key in standard_keys:
            continue
        if value is None:
            continue
        if isinstance(value, str) and value.strip() == "":
            continue
        if isinstance(value, (list, dict)) and len(value) == 0:
            continue
        return True
    return False


def assert_apply_failure(proc, expected_failed_at, label):
    require_rc(proc, 1, label)
    obj = parse_json_stdout(proc, label)
    for key in ("status", "applied", "skipped", "failed_at"):
        require(key in obj, "{}: missing key {!r}".format(label, key))
    require(obj["status"] == "failed", "{}: status must be 'failed', got {!r}".format(label, obj["status"]))
    require_string_list(obj["applied"], "{} applied".format(label))
    require_string_list(obj["skipped"], "{} skipped".format(label))
    require(
        obj["failed_at"] == expected_failed_at,
        "{}: failed_at expected {!r}, got {!r}".format(label, expected_failed_at, obj["failed_at"]),
    )
    require(
        has_nonempty_error_info(obj),
        "{}: failed output JSON must include non-empty error information; got keys {}".format(
            label, sorted(obj.keys())
        ),
    )
    return obj


def record_check(name, func):
    try:
        func()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append("{}: {}: {}".format(name, type(exc).__name__, exc))


def check_deliverable():
    require(os.path.isdir(WORKSPACE), "workspace directory does not exist: {}".format(WORKSPACE))
    require(
        os.path.isfile(os.path.join(WORKSPACE, "migrate.py")),
        "root migrate.py is missing in workspace",
    )


def check_basic_plan_and_apply():
    with tempfile.TemporaryDirectory(prefix="mig_check_basic_") as root:
        migration_dir, db_path, paths = setup_case(
            root, [migration_001(), migration_002()]
        )

        plan1 = run_cli(migration_dir, db_path, "plan")
        assert_plan(plan1, [], [ID1, ID2], "initial plan")

        plan2 = run_cli(migration_dir, db_path, "plan")
        assert_plan(plan2, [], [ID1, ID2], "repeated initial plan")
        require(
            plan1.stdout == plan2.stdout,
            "repeated plan stdout is not byte-identical",
        )

        apply_proc = run_cli(migration_dir, db_path, "apply")
        assert_apply_success(apply_proc, [ID1, ID2], [], "first apply")

        require(table_exists(db_path, "users"), "users table was not created")
        require(table_exists(db_path, "app_meta"), "app_meta table was not created")
        user_rows = db_fetchall(db_path, "SELECT name FROM users")
        require(user_rows == [("Alice",)], "unexpected users rows after apply: {!r}".format(user_rows))
        meta_rows = db_fetchall(
            db_path, "SELECT COUNT(*) FROM app_meta WHERE key = 'initialized'"
        )
        require(meta_rows == [(1,)], "initialization metadata row is missing")

        assert_schema_table(db_path, [ID1, ID2], paths)

        verify_proc = run_cli(migration_dir, db_path, "verify")
        require_rc(verify_proc, 0, "verify after successful apply")


def check_idempotent_apply_and_determinism():
    with tempfile.TemporaryDirectory(prefix="mig_check_idem_") as root:
        migration_dir, db_path, paths = setup_case(
            root, [migration_001(), migration_002()]
        )

        first = run_cli(migration_dir, db_path, "apply")
        assert_apply_success(first, [ID1, ID2], [], "initial apply")

        second = run_cli(migration_dir, db_path, "apply")
        assert_apply_success(second, [], [ID1, ID2], "second apply")

        third = run_cli(migration_dir, db_path, "apply")
        assert_apply_success(third, [], [ID1, ID2], "third apply")
        require(
            second.stdout == third.stdout,
            "repeated idempotent apply stdout is not byte-identical",
        )

        count_rows = db_fetchall(db_path, "SELECT COUNT(*) FROM users")
        require(count_rows == [(1,)], "idempotent apply duplicated data: {!r}".format(count_rows))
        assert_schema_table(db_path, [ID1, ID2], paths)

        plan1 = run_cli(migration_dir, db_path, "plan")
        assert_plan(plan1, [ID1, ID2], [], "plan after full apply")
        plan2 = run_cli(migration_dir, db_path, "plan")
        assert_plan(plan2, [ID1, ID2], [], "repeated plan after full apply")
        require(
            plan1.stdout == plan2.stdout,
            "repeated plan after apply stdout is not byte-identical",
        )


def check_partial_applied_pending():
    with tempfile.TemporaryDirectory(prefix="mig_check_partial_") as root:
        migration_dir, db_path, paths = setup_case(root, [migration_001()])
        first = run_cli(migration_dir, db_path, "apply")
        assert_apply_success(first, [ID1], [], "apply only 001")

        paths[ID2] = write_one_migration(migration_dir, migration_002())

        plan_proc = run_cli(migration_dir, db_path, "plan")
        assert_plan(plan_proc, [ID1], [ID2], "plan with one applied and one pending")

        second = run_cli(migration_dir, db_path, "apply")
        assert_apply_success(second, [ID2], [ID1], "apply pending 002 only")

        assert_schema_table(db_path, [ID1, ID2], paths)
        count_rows = db_fetchall(db_path, "SELECT COUNT(*) FROM users")
        require(count_rows == [(1,)], "unexpected users count after partial apply")


def check_failed_verify_rollback_and_stop():
    with tempfile.TemporaryDirectory(prefix="mig_check_failverify_") as root:
        m003 = {
            "id": ID3,
            "depends_on": [ID2],
            "up": [
                "CREATE TABLE should_rollback (id INTEGER PRIMARY KEY)",
                "INSERT INTO should_rollback (id) VALUES (1)",
            ],
            "verify": [
                {
                    "sql": "SELECT COUNT(*) FROM should_rollback",
                    "expect": 2,
                }
            ],
        }
        m004 = {
            "id": ID4,
            "depends_on": [ID3],
            "up": ["CREATE TABLE should_not_exist_after_bad (id INTEGER PRIMARY KEY)"],
            "verify": [],
        }
        migration_dir, db_path, paths = setup_case(
            root,
            [migration_001(), migration_002(), m003, m004],
        )

        proc = run_cli(migration_dir, db_path, "apply")
        obj = assert_apply_failure(proc, ID3, "apply with failing verify")
        require(
            obj["applied"] == [ID1, ID2],
            "successful migrations before failure should be {!r}, got {!r}".format(
                [ID1, ID2], obj["applied"]
            ),
        )
        require(obj["skipped"] == [], "skipped should be empty on fresh failing run")

        require(
            not table_exists(db_path, "should_rollback"),
            "failed migration's table change was not rolled back",
        )
        require(
            not table_exists(db_path, "should_not_exist_after_bad"),
            "migration depending on failed migration was executed",
        )
        assert_schema_table(db_path, [ID1, ID2], paths)
        user_rows = db_fetchall(db_path, "SELECT name FROM users")
        require(user_rows == [("Alice",)], "pre-failure data was not preserved")

        plan_proc = run_cli(migration_dir, db_path, "plan")
        assert_plan(
            plan_proc,
            [ID1, ID2],
            [ID3, ID4],
            "plan after failed migration",
        )


def check_failed_up_rolls_back():
    with tempfile.TemporaryDirectory(prefix="mig_check_failup_") as root:
        m_bad = {
            "id": "002_bad_sql",
            "depends_on": [ID1],
            "up": [
                "CREATE TABLE partial_table (id INTEGER PRIMARY KEY)",
                "INSERT INTO partial_table (id) VALUES (1)",
                "INSERT INTO definitely_missing_table (id) VALUES (1)",
            ],
            "verify": [],
        }
        migration_dir, db_path, paths = setup_case(
            root, [migration_001(), m_bad]
        )

        proc = run_cli(migration_dir, db_path, "apply")
        assert_apply_failure(proc, "002_bad_sql", "apply with failing SQL statement")
        require(
            not table_exists(db_path, "partial_table"),
            "changes made before failing up statement were not rolled back",
        )
        assert_schema_table(db_path, [ID1], {ID1: paths[ID1]})


def check_checksum_change_rejected_everywhere():
    with tempfile.TemporaryDirectory(prefix="mig_check_checksum_") as root:
        migration_dir, db_path, paths = setup_case(
            root, [migration_001(), migration_002()]
        )
        proc = run_cli(migration_dir, db_path, "apply")
        assert_apply_success(proc, [ID1, ID2], [], "baseline apply before checksum change")

        pending_migration = {
            "id": "003_pending",
            "depends_on": [ID2],
            "up": ["CREATE TABLE should_not_create_when_checksum_bad (id INTEGER)"],
            "verify": [],
        }
        write_one_migration(migration_dir, pending_migration)

        with open(paths[ID1], "ab") as handle:
            handle.write(b" \n")

        plan_proc = run_cli(migration_dir, db_path, "plan")
        require_rc(plan_proc, 2, "plan after applied migration checksum change")

        apply_proc = run_cli(migration_dir, db_path, "apply")
        require_rc(apply_proc, 2, "apply after applied migration checksum change")

        verify_proc = run_cli(migration_dir, db_path, "verify")
        require_rc(verify_proc, 2, "verify after applied migration checksum change")

        require(
            not table_exists(db_path, "should_not_create_when_checksum_bad"),
            "apply executed pending migration despite checksum mismatch",
        )
        schema_rows = db_fetchall(db_path, "SELECT id FROM schema_migrations")
        ids = {row[0] for row in schema_rows}
        require(ids == {ID1, ID2}, "checksum failure changed schema_migrations: {!r}".format(ids))


def check_unknown_dependency():
    with tempfile.TemporaryDirectory(prefix="mig_check_unknown_") as root:
        bad = {
            "id": "001_unknown_dep",
            "depends_on": ["999_does_not_exist"],
            "up": ["CREATE TABLE should_not_exist_unknown (id INTEGER)"],
            "verify": [],
        }
        migration_dir, db_path, paths = setup_case(root, [bad])

        plan_proc = run_cli(migration_dir, db_path, "plan")
        require_rc(plan_proc, 2, "plan with unknown dependency")
        apply_proc = run_cli(migration_dir, db_path, "apply")
        require_rc(apply_proc, 2, "apply with unknown dependency")
        require(
            not table_exists(db_path, "should_not_exist_unknown"),
            "unknown-dependency migration was executed",
        )


def check_dependency_cycle():
    with tempfile.TemporaryDirectory(prefix="mig_check_cycle_") as root:
        a = {
            "id": "001_cycle_a",
            "depends_on": ["002_cycle_b"],
            "up": ["CREATE TABLE cycle_a_table (id INTEGER)"],
            "verify": [],
        }
        b = {
            "id": "002_cycle_b",
            "depends_on": ["001_cycle_a"],
            "up": ["CREATE TABLE cycle_b_table (id INTEGER)"],
            "verify": [],
        }
        migration_dir, db_path, paths = setup_case(root, [a, b])

        plan_proc = run_cli(migration_dir, db_path, "plan")
        require_rc(plan_proc, 2, "plan with dependency cycle")
        apply_proc = run_cli(migration_dir, db_path, "apply")
        require_rc(apply_proc, 2, "apply with dependency cycle")
        require(not table_exists(db_path, "cycle_a_table"), "cycle migration A was executed")
        require(not table_exists(db_path, "cycle_b_table"), "cycle migration B was executed")


def check_malformed_json():
    with tempfile.TemporaryDirectory(prefix="mig_check_malformed_") as root:
        migration_dir, db_path, paths = setup_case(
            root, [], raw_files=[("001_broken.json", b'{"id": "broken",')]
        )
        plan_proc = run_cli(migration_dir, db_path, "plan")
        require_rc(plan_proc, 2, "plan with malformed JSON")
        apply_proc = run_cli(migration_dir, db_path, "apply")
        require_rc(apply_proc, 2, "apply with malformed JSON")


def check_missing_field():
    with tempfile.TemporaryDirectory(prefix="mig_check_missing_") as root:
        missing = {
            "id": "001_missing_depends",
            "up": ["CREATE TABLE should_not_exist_missing (id INTEGER)"],
            "verify": [],
        }
        migration_dir, db_path, paths = setup_case(root, [missing])
        plan_proc = run_cli(migration_dir, db_path, "plan")
        require_rc(plan_proc, 2, "plan with missing required field")
        apply_proc = run_cli(migration_dir, db_path, "apply")
        require_rc(apply_proc, 2, "apply with missing required field")
        require(
            not table_exists(db_path, "should_not_exist_missing"),
            "migration with missing field was executed",
        )


def check_wrong_field_type():
    with tempfile.TemporaryDirectory(prefix="mig_check_wrongtype_") as root:
        wrong = {
            "id": "001_wrong_type",
            "depends_on": [],
            "up": "CREATE TABLE should_not_exist_wrong_type (id INTEGER)",
            "verify": [],
        }
        migration_dir, db_path, paths = setup_case(root, [wrong])
        plan_proc = run_cli(migration_dir, db_path, "plan")
        require_rc(plan_proc, 2, "plan with wrong field type")
        apply_proc = run_cli(migration_dir, db_path, "apply")
        require_rc(apply_proc, 2, "apply with wrong field type")
        require(
            not table_exists(db_path, "should_not_exist_wrong_type"),
            "migration with wrong field type was executed",
        )


def check_verify_valid_and_mismatch():
    with tempfile.TemporaryDirectory(prefix="mig_check_verify_") as root:
        migration_dir, db_path, paths = setup_case(
            root, [migration_001(), migration_002()]
        )
        apply_proc = run_cli(migration_dir, db_path, "apply")
        assert_apply_success(apply_proc, [ID1, ID2], [], "apply before verify checks")

        valid_verify = run_cli(migration_dir, db_path, "verify")
        require_rc(valid_verify, 0, "verify on valid state")

        db_execute(
            db_path,
            "DELETE FROM app_meta WHERE key = 'initialized'",
        )

        invalid_verify = run_cli(migration_dir, db_path, "verify")
        require_rc(invalid_verify, 1, "verify after breaking earlier migration assertion")

        assert_schema_table(db_path, [ID1, ID2], paths)


def check_dependency_order_not_lexical():
    with tempfile.TemporaryDirectory(prefix="mig_check_order_") as root:
        z_base = {
            "id": "z_base",
            "depends_on": [],
            "up": [
                "CREATE TABLE ordered_items (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
            ],
            "verify": [],
        }
        a_after = {
            "id": "a_after",
            "depends_on": ["z_base"],
            "up": ["INSERT INTO ordered_items (value) VALUES ('ok')"],
            "verify": [
                {
                    "sql": "SELECT COUNT(*) FROM ordered_items",
                    "expect": 1,
                }
            ],
        }
        migration_dir, db_path, paths = setup_case(root, [z_base, a_after])

        plan_proc = run_cli(migration_dir, db_path, "plan")
        assert_plan(plan_proc, [], ["z_base", "a_after"], "dependency-ordered plan")

        apply_proc = run_cli(migration_dir, db_path, "apply")
        assert_apply_success(
            apply_proc, ["z_base", "a_after"], [], "dependency-ordered apply"
        )

        verify_proc = run_cli(migration_dir, db_path, "verify")
        require_rc(verify_proc, 0, "verify after dependency-ordered apply")
        assert_schema_table(db_path, ["z_base", "a_after"], paths)


def emit_result():
    passed = len(FAILURES) == 0 and all(item["pass"] for item in CHECKS)
    result = {
        "pass": passed,
        "checks": CHECKS,
        "failures": FAILURES,
    }
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0 if passed else 1


def main():
    global WORKSPACE

    if len(sys.argv) < 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: workspace_dir argument is required")
        return emit_result()

    WORKSPACE = os.path.abspath(sys.argv[1])

    if not os.path.isdir(WORKSPACE):
        CHECKS.append({"name": "workspace_directory", "pass": False})
        FAILURES.append("workspace_directory: not a directory: {}".format(WORKSPACE))
        return emit_result()

    tests = [
        ("deliverable_migrate_py", check_deliverable),
        ("basic_plan_and_apply", check_basic_plan_and_apply),
        ("idempotent_apply_and_determinism", check_idempotent_apply_and_determinism),
        ("partial_applied_pending_plan", check_partial_applied_pending),
        ("failed_verify_rolls_back_and_stops", check_failed_verify_rollback_and_stop),
        ("failed_up_statement_rolls_back", check_failed_up_rolls_back),
        ("checksum_change_rejected_by_plan_apply_verify", check_checksum_change_rejected_everywhere),
        ("unknown_dependency_rejected", check_unknown_dependency),
        ("dependency_cycle_rejected", check_dependency_cycle),
        ("malformed_json_rejected", check_malformed_json),
        ("missing_field_rejected", check_missing_field),
        ("wrong_field_type_rejected", check_wrong_field_type),
        ("verify_valid_and_mismatched_state", check_verify_valid_and_mismatch),
        ("dependency_order_plan_apply", check_dependency_order_not_lexical),
    ]

    for name, func in tests:
        record_check(name, func)

    return emit_result()


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:
        CHECKS.append({"name": "unhandled_script_error", "pass": False})
        FAILURES.append("unhandled_script_error: {}: {}".format(type(exc).__name__, exc))
        exit_code = emit_result()
    sys.exit(exit_code)
