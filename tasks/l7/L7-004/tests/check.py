#!/usr/bin/env python3
"""Hidden verifier for L7-004 (dbmigrate)."""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

CHECKS = []
FAILURES = []
ROOT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path.cwd().resolve()
BASELINE_DIR = None
SKIP_PARTS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache"}
NON_PRODUCTION_DIRS = {"tests", "tools", "examples", "sample"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run_check(name, fn):
    try:
        detail = fn()
        entry = {"name": name, "pass": True}
        if detail:
            entry["detail"] = detail
        CHECKS.append(entry)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip() or type(exc).__name__
        if len(msg) > 1000:
            msg = msg[:1000] + "..."
        CHECKS.append({"name": name, "pass": False, "detail": msg})
        FAILURES.append(f"{name}: {msg}")


def env_for(workspace: Path) -> dict:
    env = os.environ.copy()
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(workspace),
        }
    )
    return env


def run_cli(workspace: Path, *args, timeout: int = 60):
    return subprocess.run(
        [sys.executable, "-m", "dbmigrate", *[str(a) for a in args]],
        cwd=str(workspace),
        env=env_for(workspace),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def git_bytes(*args: str):
    return subprocess.run(
        ["git", *args],
        cwd=str(ROOT),
        capture_output=True,
        timeout=60,
    )


def export_baseline(dest: Path) -> None:
    proc = git_bytes("archive", "--format=tar", "baseline")
    if proc.returncode != 0:
        raise RuntimeError(
            "git baseline tag is missing or unreadable: "
            + proc.stderr.decode("utf-8", "replace").strip()
        )
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
        tf.extractall(dest)


def copy_workspace(src: Path, dst: Path) -> None:
    def ignore(directory, names):
        return [n for n in names if n in SKIP_PARTS]

    shutil.copytree(src, dst, ignore=ignore)


def normalize_ast(source: str) -> str:
    tree = ast.parse(source)

    class Normalize(ast.NodeTransformer):
        def visit_Constant(self, node):
            if isinstance(node.value, str):
                return ast.copy_location(ast.Constant(value="<str>"), node)
            return node

    tree = Normalize().visit(tree)
    ast.fix_missing_locations(tree)
    return ast.dump(tree, include_attributes=False)


def is_production_path(rel: Path) -> bool:
    if any(part in SKIP_PARTS for part in rel.parts):
        return False
    if rel.suffix != ".py":
        return False
    if any(part in NON_PRODUCTION_DIRS for part in rel.parts):
        return False
    return True


def write_migration(directory: Path, name: str, sql: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(sql, encoding="utf-8")


def db_versions(db_path: Path) -> list[int]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
        return [int(row[0]) for row in rows]
    finally:
        conn.close()


def db_objects(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index','view','trigger') "
            "AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        conn.close()


def db_scalar(db_path: Path, sql: str):
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(sql).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def check_review_document():
    path = ROOT / "MIGRATION_REVIEW.md"
    require(path.is_file(), "MIGRATION_REVIEW.md is missing")
    text = path.read_text(encoding="utf-8", errors="replace")
    require(len(text.strip()) >= 500, "MIGRATION_REVIEW.md is too short to be a review record")
    low = text.lower()
    require("baseline" in low or "基线" in text, "missing baseline reproduction reference")
    require(
        re.search(r"python3?\s+-m\s+dbmigrate\s+(status|up|verify)", text),
        "missing reproducible dbmigrate command for baseline evidence",
    )
    require(
        re.search(r"\.sql|migrations", text),
        "missing concrete migration input description",
    )
    require(
        ("期望" in text and "实际" in text)
        or ("expected" in low and "actual" in low)
        or "差异" in text,
        "missing expected vs actual difference description",
    )
    require(
        re.search(r"dbmigrate/[A-Za-z0-9_]+\.py", text),
        "missing source code location (dbmigrate/<module>.py)",
    )
    require(
        ("风险" in text or "risk" in low) and ("成本" in text or "cost" in low),
        "candidate comparison must cover risk and cost",
    )
    markers = set(re.findall(r"候选\s*([A-Za-z0-9一二三四五六])", text))
    require(
        len(markers) >= 2 or len(re.findall(r"候选事项", text)) >= 2,
        "must compare at least two candidate items",
    )
    require(
        re.search(r"优先|priority|P0|排序", text, re.I),
        "missing final priority decision",
    )
    require(
        re.search(r"成功标准|success criteria|验收标准|验收目标", text, re.I),
        "missing success criteria",
    )
    require(
        re.search(r"改动前|改动后|修复前|修复后|before|after", text, re.I),
        "missing before/after validation evidence",
    )
    require(
        "test_regressions" in text or "回归测试" in text,
        "missing regression test description",
    )
    return "MIGRATION_REVIEW.md content checks passed"


def check_substantive_source_diff():
    require(BASELINE_DIR and BASELINE_DIR.is_dir(), "baseline snapshot unavailable")
    changed = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if not is_production_path(rel):
            continue
        current = path.read_text(encoding="utf-8", errors="replace")
        baseline_path = BASELINE_DIR / rel
        if baseline_path.is_file():
            baseline = baseline_path.read_text(encoding="utf-8", errors="replace")
            if current == baseline:
                continue
            try:
                if normalize_ast(current) != normalize_ast(baseline):
                    changed.append(rel.as_posix())
            except SyntaxError as exc:
                raise RuntimeError(f"{rel.as_posix()}: syntax error: {exc}") from exc
        else:
            try:
                tree = ast.parse(current)
            except SyntaxError as exc:
                raise RuntimeError(f"{rel.as_posix()}: syntax error: {exc}") from exc
            has_real_code = any(
                not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
                for node in tree.body
            )
            if has_real_code:
                changed.append(rel.as_posix())
    require(
        changed,
        "no substantive non-doc source change relative to baseline "
        "(only comments, docstrings or output strings changed)",
    )
    return "changed source files: " + ", ".join(changed)


def check_no_third_party_dependencies():
    local_names = set()
    for entry in ROOT.iterdir():
        if entry.is_dir() and entry.name not in SKIP_PARTS:
            local_names.add(entry.name)
        elif entry.suffix == ".py":
            local_names.add(entry.stem)
    bad = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if not is_production_path(rel):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError as exc:
            raise RuntimeError(f"{rel.as_posix()}: syntax error: {exc}") from exc
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    continue
                if node.module:
                    names = [node.module.split(".")[0]]
            for name in names:
                if name in sys.stdlib_module_names or name in local_names or name == "dbmigrate":
                    continue
                bad.append(f"{rel.as_posix()}: {name}")
    require(not bad, "non-stdlib imports found: " + ", ".join(sorted(set(bad))))
    return "only stdlib/local imports in production modules"


def check_original_tests_pass():
    require(BASELINE_DIR and (BASELINE_DIR / "tests").is_dir(), "baseline tests missing")
    with tempfile.TemporaryDirectory(prefix="ib_l7004_orig_") as td:
        run_dir = Path(td) / "workspace"
        copy_workspace(ROOT, run_dir)
        shutil.rmtree(run_dir / "tests", ignore_errors=True)
        shutil.copytree(BASELINE_DIR / "tests", run_dir / "tests")
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=str(run_dir),
            env=env_for(run_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        require(
            proc.returncode == 0,
            "baseline original tests failed on current code: "
            + (proc.stdout + "\n" + proc.stderr).strip()[-800:],
        )
    return "baseline tests restored and passed"


def collect_changed_test_files():
    test_changes = []
    test_dir_changes = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if any(part in SKIP_PARTS for part in rel.parts):
            continue
        baseline_path = BASELINE_DIR / rel
        if baseline_path.is_file():
            try:
                if path.read_bytes() == baseline_path.read_bytes():
                    continue
            except OSError:
                continue
        if rel.parts and rel.parts[0] == "tests" and path.suffix == ".py":
            test_dir_changes.append(rel.as_posix())
        if path.suffix == ".py" and (
            (rel.parts and rel.parts[0] == "tests")
            or path.name.startswith("test_")
            or path.name.endswith("_test.py")
        ):
            test_changes.append(rel.as_posix())
    test_files = [
        rel
        for rel in test_changes
        if (ROOT / rel).is_file()
        and re.search(
            r"^\s*def\s+test",
            (ROOT / rel).read_text(encoding="utf-8", errors="replace"),
            re.M,
        )
    ]
    return test_files, sorted(set(test_dir_changes))


def run_test_files(workspace: Path, rel_files: list[str], timeout: int = 120):
    if not rel_files:
        return subprocess.CompletedProcess([], 1, "", "no test files")
    has_pytest = importlib.util.find_spec("pytest") is not None
    env = env_for(workspace)
    if has_pytest:
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            *rel_files,
        ]
        return subprocess.run(
            cmd,
            cwd=str(workspace),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    code = (
        "import importlib.util, sys, unittest\n"
        "path = sys.argv[1]\n"
        "spec = importlib.util.spec_from_file_location('ib_test_module', path)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "suite = unittest.defaultTestLoader.loadTestsFromModule(mod)\n"
        "res = unittest.TextTestRunner(verbosity=2).run(suite)\n"
        "sys.exit(0 if res.wasSuccessful() else 1)\n"
    )
    results = []
    for rel in rel_files:
        proc = subprocess.run(
            [sys.executable, "-c", code, str(workspace / rel)],
            cwd=str(workspace),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        results.append(proc)
        if proc.returncode != 0:
            break
    if all(p.returncode == 0 for p in results):
        return results[-1]
    return next(p for p in results if p.returncode != 0)


def check_new_regression_tests():
    require(BASELINE_DIR and BASELINE_DIR.is_dir(), "baseline snapshot unavailable")
    test_files, test_dir_changes = collect_changed_test_files()
    require(test_files, "no new or modified test files with test functions found")

    with tempfile.TemporaryDirectory(prefix="ib_l7004_newtests_") as td:
        tmp = Path(td)
        current_dir = tmp / "current"
        copy_workspace(ROOT, current_dir)
        proc = run_test_files(current_dir, test_files)
        require(
            proc.returncode == 0,
            "new regression tests fail on current code: "
            + (proc.stdout + "\n" + proc.stderr).strip()[-800:],
        )

        baseline_dir = tmp / "baseline_plus_tests"
        shutil.copytree(BASELINE_DIR, baseline_dir)
        overlay = sorted(set(test_dir_changes) | set(test_files))
        for rel in overlay:
            src = ROOT / rel
            if not src.is_file():
                continue
            dst = baseline_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        proc = run_test_files(baseline_dir, test_files)
        require(
            proc.returncode != 0,
            "new regression tests unexpectedly pass on baseline code",
        )
    return f"regression tests pass current and fail baseline: {', '.join(test_files)}"


def build_legacy_db(db_path: Path, migrations: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE schema_migrations ("
            "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
        )
        for version, name, applied_at in (
            (1, "001_create_users.sql", "2025-01-01T00:00:00Z"),
            (2, "002_create_notes.sql", "2025-01-01T00:00:01Z"),
        ):
            conn.executescript((migrations / name).read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, applied_at),
            )
        conn.commit()
    finally:
        conn.close()


def check_compatibility_legacy():
    with tempfile.TemporaryDirectory(prefix="ib_l7004_compat_") as td:
        tmp = Path(td)
        migrations = tmp / "migrations"
        write_migration(
            migrations,
            "001_create_users.sql",
            "CREATE TABLE legacy_users (id INTEGER PRIMARY KEY, name TEXT NOT NULL);\n"
            "INSERT INTO legacy_users(id, name) VALUES (1, 'alice');\n",
        )
        write_migration(
            migrations,
            "002_create_notes.sql",
            "CREATE TABLE legacy_notes (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL);\n",
        )
        db = tmp / "legacy.db"
        build_legacy_db(db, migrations)
        write_migration(
            migrations,
            "003_create_events.sql",
            "CREATE TABLE legacy_events (id INTEGER PRIMARY KEY);\n",
        )

        status = run_cli(ROOT, "status", "--db", db, "--migrations", migrations)
        require(status.returncode == 0, f"status failed on legacy database: {status.stderr}")
        require("applied: 1,2" in status.stdout, f"legacy status output unexpected: {status.stdout}")
        require("pending: 3" in status.stdout, f"legacy pending output unexpected: {status.stdout}")

        up = run_cli(ROOT, "up", "--db", db, "--migrations", migrations)
        require(up.returncode == 0, f"up failed on legacy database: {up.stderr}")
        verify = run_cli(ROOT, "verify", "--db", db, "--migrations", migrations)
        require(verify.returncode == 0, f"verify failed after legacy upgrade: {verify.stderr}")
        require("OK" in verify.stdout, f"verify did not print OK: {verify.stdout}")

        conn = sqlite3.connect(str(db))
        try:
            rows = conn.execute(
                "SELECT version, name, applied_at FROM schema_migrations "
                "WHERE version IN (1, 2) ORDER BY version"
            ).fetchall()
        finally:
            conn.close()
        require(
            rows
            == [
                (1, "001_create_users.sql", "2025-01-01T00:00:00Z"),
                (2, "002_create_notes.sql", "2025-01-01T00:00:01Z"),
            ],
            f"legacy metadata rows changed: {rows}",
        )
        require(db_versions(db) == [1, 2, 3], "migration 3 not recorded on legacy upgrade")
        require("legacy_events" in db_objects(db), "migration 3 schema missing")
        require(db_scalar(db, "SELECT COUNT(*) FROM legacy_users") == 1, "old data not preserved")
    return "legacy three-column metadata database readable, upgraded and preserved"


def probe_atomicity(workspace: Path):
    with tempfile.TemporaryDirectory(prefix="ib_l7004_probe_atomic_") as td:
        tmp = Path(td)
        migrations = tmp / "migrations"
        db = tmp / "app.db"
        write_migration(
            migrations,
            "001_base.sql",
            "CREATE TABLE base (id INTEGER PRIMARY KEY, note TEXT NOT NULL);\n"
            "INSERT INTO base(id, note) VALUES (1, 'ok');\n",
        )
        proc = run_cli(workspace, "up", "--db", db, "--migrations", migrations)
        require(proc.returncode == 0, f"initial up failed: {proc.stderr}")
        require(db_versions(db) == [1], f"initial versions unexpected: {db_versions(db)}")

        write_migration(
            migrations,
            "002_partial.sql",
            "CREATE TABLE partial_a (id INTEGER);\n"
            "INSERT INTO partial_a(id) VALUES (1);\n"
            "CREATE TABLE partial_b (id INTEGER);\n"
            "INSERT INTO definitely_missing(id) VALUES (1);\n",
        )
        write_migration(
            migrations,
            "003_later.sql",
            "CREATE TABLE later (id INTEGER);\n",
        )
        proc = run_cli(workspace, "up", "--db", db, "--migrations", migrations)
        require(proc.returncode != 0, "failing migration unexpectedly returned 0")
        objects = db_objects(db)
        require("partial_a" not in objects, "partial_a leaked after failed migration")
        require("partial_b" not in objects, "partial_b leaked after failed migration")
        require("later" not in objects, "later migration was applied after failure")
        require(db_versions(db) == [1], f"unexpected versions after failure: {db_versions(db)}")
        require(db_scalar(db, "SELECT COUNT(*) FROM base") == 1, "base data changed")

        write_migration(
            migrations,
            "002_partial.sql",
            "CREATE TABLE fixed_two (id INTEGER PRIMARY KEY);\n"
            "INSERT INTO fixed_two(id) VALUES (7);\n",
        )
        proc = run_cli(workspace, "up", "--db", db, "--migrations", migrations)
        require(proc.returncode == 0, f"up after fixing migration failed: {proc.stderr}")
        require(db_versions(db) == [1, 2, 3], f"versions after recovery: {db_versions(db)}")
        require("fixed_two" in db_objects(db), "fixed migration schema missing")
        require("later" in db_objects(db), "later migration schema missing")
        require(db_scalar(db, "SELECT id FROM fixed_two") == 7, "fixed migration data missing")
        verify = run_cli(workspace, "verify", "--db", db, "--migrations", migrations)
        require(verify.returncode == 0, f"verify failed after recovered up: {verify.stderr}")
        return True


def probe_integrity(workspace: Path):
    with tempfile.TemporaryDirectory(prefix="ib_l7004_probe_integrity_") as td:
        tmp = Path(td)
        migrations = tmp / "migrations"
        db = tmp / "app.db"
        write_migration(migrations, "001_one.sql", "CREATE TABLE one (id INTEGER);\n")
        write_migration(migrations, "002_two.sql", "CREATE TABLE two (id INTEGER);\n")
        proc = run_cli(workspace, "up", "--db", db, "--migrations", migrations)
        require(proc.returncode == 0, f"initial up failed: {proc.stderr}")
        require(db_versions(db) == [1, 2], "initial versions unexpected")

        path = migrations / "001_one.sql"
        path.write_text(path.read_text(encoding="utf-8") + "-- tampered\n", encoding="utf-8")
        verify = run_cli(workspace, "verify", "--db", db, "--migrations", migrations)
        require(verify.returncode != 0, "verify accepted modified applied migration")
        write_migration(migrations, "003_three.sql", "CREATE TABLE three (id INTEGER);\n")
        proc = run_cli(workspace, "up", "--db", db, "--migrations", migrations)
        require(proc.returncode != 0, "up accepted modified applied migration")
        require(db_versions(db) == [1, 2], f"up changed versions after tamper: {db_versions(db)}")
        require("three" not in db_objects(db), "up applied new migration after tamper")
        return True


def probe_concurrency(workspace: Path):
    with tempfile.TemporaryDirectory(prefix="ib_l7004_probe_concurrent_") as td:
        tmp = Path(td)
        migrations = tmp / "migrations"
        db = tmp / "app.db"
        write_migration(
            migrations,
            "001_init.sql",
            "CREATE TABLE seed (id INTEGER PRIMARY KEY);\n"
            "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 3000) "
            "INSERT INTO seed(id) SELECT x FROM cnt;\n"
            "CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);\n"
            "INSERT INTO accounts(id, name) VALUES (1, 'alice');\n"
            "INSERT INTO accounts(id, name) VALUES (2, 'bob');\n",
        )
        write_migration(
            migrations,
            "002_notes.sql",
            "CREATE TABLE notes (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL);\n"
            "INSERT INTO notes(id, account_id) VALUES (1, 1);\n",
        )
        cmd = [
            sys.executable,
            "-m",
            "dbmigrate",
            "up",
            "--db",
            str(db),
            "--migrations",
            str(migrations),
        ]
        env = env_for(workspace)
        p1 = subprocess.Popen(
            cmd,
            cwd=str(workspace),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p2 = subprocess.Popen(
            cmd,
            cwd=str(workspace),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out1, err1 = p1.communicate(timeout=30)
        out2, err2 = p2.communicate(timeout=30)
        require(p1.returncode == 0, f"concurrent process 1 failed: {err1 or out1}")
        require(p2.returncode == 0, f"concurrent process 2 failed: {err2 or out2}")
        require(db_versions(db) == [1, 2], f"concurrent versions unexpected: {db_versions(db)}")
        require(db_scalar(db, "SELECT COUNT(*) FROM seed") == 3000, "seed data mismatch")
        require(db_scalar(db, "SELECT COUNT(*) FROM accounts") == 2, "accounts data duplicated/lost")
        require(db_scalar(db, "SELECT COUNT(*) FROM notes") == 1, "notes data duplicated/lost")
        verify = run_cli(workspace, "verify", "--db", db, "--migrations", migrations)
        require(verify.returncode == 0, f"verify failed after concurrent up: {verify.stderr}")
        return True


def probe_status_edges(workspace: Path):
    with tempfile.TemporaryDirectory(prefix="ib_l7004_probe_state_") as td:
        tmp = Path(td)
        migrations = tmp / "migrations"
        db = tmp / "future.db"
        write_migration(migrations, "001_one.sql", "CREATE TABLE one (id INTEGER);\n")
        write_migration(migrations, "002_two.sql", "CREATE TABLE two (id INTEGER);\n")
        proc = run_cli(workspace, "up", "--db", db, "--migrations", migrations)
        require(proc.returncode == 0, f"initial up failed: {proc.stderr}")
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                (99, "099_future.sql", "2025-01-01T00:00:00Z"),
            )
            conn.commit()
        finally:
            conn.close()
        write_migration(migrations, "003_three.sql", "CREATE TABLE three (id INTEGER);\n")
        for command in ("status", "verify", "up"):
            proc = run_cli(workspace, command, "--db", db, "--migrations", migrations)
            require(proc.returncode != 0, f"{command} accepted unknown future version 99")
        require(db_versions(db) == [1, 2, 99], f"versions changed on future version: {db_versions(db)}")
        require("three" not in db_objects(db), "up applied migration despite future version")

        missing_dir = tmp / "missing_migrations"
        missing_db = tmp / "missing.db"
        write_migration(missing_dir, "001_one.sql", "CREATE TABLE one (id INTEGER);\n")
        write_migration(missing_dir, "002_two.sql", "CREATE TABLE two (id INTEGER);\n")
        proc = run_cli(workspace, "up", "--db", missing_db, "--migrations", missing_dir)
        require(proc.returncode == 0, f"missing-file setup up failed: {proc.stderr}")
        (missing_dir / "002_two.sql").unlink()
        for command in ("status", "verify"):
            proc = run_cli(workspace, command, "--db", missing_db, "--migrations", missing_dir)
            require(proc.returncode != 0, f"{command} accepted missing migration file")
        return True


def check_task_behavior():
    probes = [
        ("atomicity", probe_atomicity),
        ("integrity", probe_integrity),
        ("concurrency", probe_concurrency),
        ("status_edges", probe_status_edges),
    ]
    outcomes = []
    for name, fn in probes:
        try:
            ok = bool(fn(ROOT))
            outcomes.append(f"{name}={'pass' if ok else 'fail'}")
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).replace("\n", " ").strip()[:200]
            outcomes.append(f"{name}=fail({msg})")
    passed = [item for item in outcomes if item.endswith("=pass")]
    require(passed, "no task-specific behavior probe passed: " + "; ".join(outcomes))
    return "; ".join(outcomes)


def main() -> int:
    global BASELINE_DIR
    BASELINE_DIR = Path(tempfile.mkdtemp(prefix="ib_l7004_baseline_"))
    try:
        try:
            export_baseline(BASELINE_DIR)
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "baseline_git", "pass": False, "detail": str(exc)})
            FAILURES.append(f"baseline_git: {exc}")
        else:
            run_check("review_document", check_review_document)
            run_check("substantive_source_diff", check_substantive_source_diff)
            run_check("no_third_party_dependencies", check_no_third_party_dependencies)
            run_check("original_tests_pass", check_original_tests_pass)
            run_check("new_regression_tests", check_new_regression_tests)
            run_check("compatibility_legacy", check_compatibility_legacy)
            run_check("task_specific_behavior", check_task_behavior)
    finally:
        shutil.rmtree(BASELINE_DIR, ignore_errors=True)
    result = {"pass": not FAILURES, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
