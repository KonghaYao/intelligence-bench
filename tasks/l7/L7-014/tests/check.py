#!/usr/bin/env python3
"""Hidden verifier for L7-014 ledger_import."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from decimal import Decimal
from pathlib import Path

CHECKS: list[dict] = []
FAILURES: list[str] = []
WORKSPACE: Path | None = None
VERIFY_RESULT: dict | None = None

PROTECTED = {
    "batches/batch-001/payments.json": "735f6c5b717e53fcf61ecd7ff755747735cad5b0c77ec506988731b6cbfc594c",
    "batches/batch-001/transactions.csv": "2a00030b93d351e05a949e0cb7c40903185f3398681a466be1a4c0e157891b14",
    "batches/batch-002/transactions.csv": "e82e71736478c268548c84474f5590466b643c254cc5a0dc4db5737a6783bdd9",
    "batches/batch-003-invalid/transactions.csv": "57c7ce4290848e953e0a9dc5c4c9bdfc8e3708d7917b05992fbe11720ee5e588",
    "batches/legacy-batch/transactions.csv": "e68e37fb4b179303853df5c0240e8f177ffd27087f8a039f78618c624cef6954",
    "batches/same-content/transactions.csv": "f9003a7962c936b2d7acbe21813816bc2f83e13e5e9d7ae42b6120f41f717139",
    "issues/ledger-088.md": "819c2dd7c206de0300db01ad8faa87c4d6aba3885f718f05b48da19ed450a16b",
    "legacy_db/ledger-legacy.sqlite": "8921eb1abf86e5a0e212ea6bf16ad587175514544498684dbbd0b387fb2d827b",
    "reports/dedup-2026-02.md": "a8cfecd33e10aaafc81195f538588ee6ea873590cf9a39980ff3a0e1a77c199f",
}

LOCAL_PACKAGES = {"ledger_import", "legacy", "tools"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def add_check(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        FAILURES.append(f"{name}: {detail}" if detail else name)


def run_check(name, fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1200:
            msg = msg[:1200] + "..."
        add_check(name, False, msg or type(exc).__name__)
    else:
        add_check(name, True)


def make_env(root: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    return env


def run_cmd(cmd: list[str], cwd: Path, timeout: int = 120):
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=make_env(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def copy_workspace(src: Path, dst: Path) -> Path:
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", ".mypy_cache")
    shutil.copytree(str(src), str(dst), ignore=ignore)
    return dst


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def batch_file_entries(batch_dir: Path) -> list[dict]:
    files = sorted(
        (p for p in batch_dir.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(batch_dir).as_posix(),
    )
    return [
        {
            "path": p.relative_to(batch_dir).as_posix(),
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
        }
        for p in files
    ]


def batch_digest(batch_dir: Path) -> str:
    h = hashlib.sha256()
    for entry in batch_file_entries(batch_dir):
        h.update(entry["path"].encode("utf-8"))
        h.update(b"\0")
        h.update(entry["sha256"].encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


def git_show_baseline(rel: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(WORKSPACE), "show", f"baseline:{rel}"],
        capture_output=True,
        timeout=30,
    )
    require(
        proc.returncode == 0,
        f"cannot read baseline:{rel}: {proc.stderr.decode(errors='replace')[:200]}",
    )
    return proc.stdout


def check_protected_files():
    for rel, digest in PROTECTED.items():
        path = WORKSPACE / rel
        require(path.is_file(), f"protected file missing: {rel}")
        require(sha256_file(path) == digest, f"protected file modified: {rel}")


def check_baseline_tests_restored():
    with tempfile.TemporaryDirectory() as td:
        ws = copy_workspace(WORKSPACE, Path(td) / "ws")
        baseline_test = git_show_baseline("tests/test_baseline.py")
        (ws / "tests").mkdir(exist_ok=True)
        (ws / "tests" / "test_baseline.py").write_bytes(baseline_test)
        proc = run_cmd(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_baseline.py"],
            ws,
            timeout=60,
        )
        require(
            proc.returncode == 0,
            f"original baseline tests failed: {(proc.stdout + proc.stderr)[-600:]}",
        )


def check_current_test_suite():
    proc = run_cmd([sys.executable, "-m", "unittest", "discover", "-s", "tests"], WORKSPACE, timeout=60)
    require(
        proc.returncode == 0,
        f"python -m unittest discover -s tests failed: {(proc.stdout + proc.stderr)[-800:]}",
    )


def _new_test_files(ws: Path) -> list[Path]:
    result = []
    tests_dir = ws / "tests"
    if not tests_dir.is_dir():
        return result
    for path in sorted(tests_dir.rglob("test_*.py")):
        rel = path.relative_to(ws).as_posix()
        if rel == "tests/test_baseline.py":
            continue
        baseline_proc = subprocess.run(
            ["git", "-C", str(WORKSPACE), "show", f"baseline:{rel}"],
            capture_output=True,
            timeout=30,
        )
        if baseline_proc.returncode != 0 or baseline_proc.stdout != path.read_bytes():
            result.append(path)
    return result


def _extract_baseline_code(dst: Path):
    proc = subprocess.run(
        ["git", "-C", str(WORKSPACE), "archive", "baseline"],
        capture_output=True,
        timeout=30,
    )
    require(proc.returncode == 0, "git archive baseline failed")
    dst.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tf:
        tf.extractall(dst)


def check_new_regression_tests():
    new_files = _new_test_files(WORKSPACE)
    require(new_files, "no new regression test files added under tests/")
    ok = False
    details = []
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for path in new_files:
            rel = path.relative_to(WORKSPACE).as_posix()
            cur = run_cmd(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", path.name],
                WORKSPACE,
                timeout=60,
            )
            base_ws = tmp / ("base_" + path.stem)
            _extract_baseline_code(base_ws)
            (base_ws / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, base_ws / rel)
            base = run_cmd(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", path.name],
                base_ws,
                timeout=60,
            )
            if cur.returncode == 0 and base.returncode != 0:
                ok = True
            details.append(f"{rel}: current={cur.returncode} baseline={base.returncode}")
    require(ok, "new regression tests must fail on baseline and pass on current: " + "; ".join(details))


def _counts_conserved(obj: dict) -> bool:
    try:
        return int(obj["input"]) == (
            int(obj["imported"]) + int(obj["duplicate_skipped"]) + int(obj["rejected"])
        )
    except Exception:
        return False


def _validate_verify_payload(result: dict) -> None:
    require(isinstance(result, dict), "verify JSON is not an object")
    require(result.get("passed") is True, "verify JSON passed is not true")
    require(result.get("schema_version") == 1, "verify schema_version must be 1")
    require(isinstance(result.get("decision"), str) and result["decision"], "verify decision missing")
    require(isinstance(result.get("hash_algorithm"), str) and result["hash_algorithm"], "hash_algorithm missing")

    batch_dirs = sorted(
        (p for p in (WORKSPACE / "batches").iterdir() if p.is_dir()), key=lambda p: p.name
    )
    entries = result.get("batches")
    require(isinstance(entries, list), "verify batches missing")
    by_name = {}
    for entry in entries:
        require(isinstance(entry, dict), "batch entry not an object")
        name = entry.get("name")
        require(isinstance(name, str), "batch entry missing name")
        by_name[name] = entry
    require(
        set(by_name) == {p.name for p in batch_dirs},
        f"verify batches {sorted(by_name)} do not match repository batches",
    )
    for batch_dir in batch_dirs:
        entry = by_name[batch_dir.name]
        expected_hash = batch_digest(batch_dir)
        require(
            entry.get("sha256") == expected_hash,
            f"batch {batch_dir.name} hash mismatch: {entry.get('sha256')} != {expected_hash}",
        )
        require(entry.get("path") == f"batches/{batch_dir.name}", f"batch {batch_dir.name} path field")
        files = entry.get("files")
        require(isinstance(files, list), f"batch {batch_dir.name} files missing")
        expected_files = {f["path"]: f["sha256"] for f in batch_file_entries(batch_dir)}
        reported_files = {f.get("path"): f.get("sha256") for f in files if isinstance(f, dict)}
        require(reported_files == expected_files, f"batch {batch_dir.name} file hashes mismatch")
        first = entry.get("first_import")
        second = entry.get("second_import")
        require(isinstance(first, dict) and isinstance(second, dict), f"batch {batch_dir.name} import counts missing")
        require(_counts_conserved(first), f"batch {batch_dir.name} first_import counts not conserved")
        require(_counts_conserved(second), f"batch {batch_dir.name} second_import counts not conserved")
        require(int(second.get("imported", 1)) == 0, f"batch {batch_dir.name} second import imported != 0")
        require(
            first.get("db_row_count") == second.get("db_row_count"),
            f"batch {batch_dir.name} row count changed on reimport",
        )

    same = result.get("same_content_scenario")
    require(isinstance(same, dict), "same_content_scenario missing")
    old = same.get("legacy_content_hash") or {}
    require(
        int(old.get("input", -1)) == 2
        and int(old.get("imported", -1)) == 1
        and int(old.get("rows", -1)) == 1
        and old.get("drops_legitimate_duplicate") is True,
        f"legacy content-hash failure not reproduced: {old}",
    )
    submitted = same.get("submitted") or {}
    require(
        int(submitted.get("input", -1)) == 2
        and int(submitted.get("imported", -1)) == 2
        and int(submitted.get("rows", -1)) == 2,
        f"submitted same-content import invalid: {submitted}",
    )
    reimport = same.get("submitted_reimport") or {}
    require(
        int(reimport.get("input", -1)) == 2
        and int(reimport.get("imported", -1)) == 0
        and int(reimport.get("duplicate_skipped", -1)) == 2
        and int(reimport.get("rows", -1)) == 2,
        f"submitted reimport summary invalid: {reimport}",
    )
    cross = same.get("cross_file_same_content") or {}
    require(
        int(cross.get("imported", -1)) == 1 and int(cross.get("rows", -1)) == 3,
        f"cross-file same content summary invalid: {cross}",
    )

    legacy = result.get("legacy_db_migration")
    require(isinstance(legacy, dict), "legacy_db_migration missing")
    require(legacy.get("migrated") is True, "legacy migration not marked migrated")
    require(legacy.get("values_preserved") is True, "legacy values not preserved")
    require(legacy.get("rows_before") == legacy.get("rows_after"), "legacy row count changed")
    require(int(legacy.get("replay_imported", -1)) == 0, "legacy replay imported rows")
    require(
        int(legacy.get("replay_duplicate_skipped", -1)) == int(legacy.get("replay_input", -2)),
        "legacy replay did not skip all rows",
    )

    invalid = result.get("invalid_batch")
    require(isinstance(invalid, dict), "invalid_batch missing")
    require(invalid.get("conserved") is True and _counts_conserved(invalid), "invalid batch counts not conserved")
    require(int(invalid.get("rejected", 0)) > 0, "invalid batch did not record rejections")

    fatal = result.get("fatal_batch")
    require(isinstance(fatal, dict), "fatal_batch missing")
    require(
        fatal.get("status") == "failed"
        and fatal.get("no_partial_writes") is True
        and int(fatal.get("db_rows_after", -1)) == 0,
        f"fatal batch atomicity evidence invalid: {fatal}",
    )

    summary = result.get("summary")
    require(isinstance(summary, dict), "summary missing")
    require(int(summary.get("legacy_policy_dropped_rows", 0)) >= 1, "legacy policy dropped rows not recorded")
    require(summary.get("submitted_policy_passed") is True, "submitted policy not marked passed")


def _run_verify_once(root: Path) -> dict:
    proc = run_cmd(
        [sys.executable, "-m", "ledger_import", "verify", "--report", "artifacts/verify.json"],
        root,
        timeout=120,
    )
    require(
        proc.returncode == 0,
        f"verify command failed rc={proc.returncode}: {(proc.stdout + proc.stderr)[-600:]}",
    )
    path = root / "artifacts" / "verify.json"
    require(path.is_file(), "artifacts/verify.json was not written")
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"artifacts/verify.json invalid JSON: {exc}") from exc
    _validate_verify_payload(result)
    return result


def check_verify_command():
    global VERIFY_RESULT
    with tempfile.TemporaryDirectory() as td:
        ws1 = copy_workspace(WORKSPACE, Path(td) / "ws1")
        result1 = _run_verify_once(ws1)
        ws2 = copy_workspace(WORKSPACE, Path(td) / "ws2")
        result2 = _run_verify_once(ws2)
        for key in (
            "decision",
            "batches",
            "same_content_scenario",
            "legacy_db_migration",
            "invalid_batch",
            "fatal_batch",
            "summary",
            "passed",
        ):
            require(
                result1.get(key) == result2.get(key),
                f"verify JSON {key} not reproducible across fresh runs",
            )
        VERIFY_RESULT = result1


def _run_import_cli(source: Path, db: Path, report: Path):
    proc = run_cmd(
        [
            sys.executable,
            "-m",
            "ledger_import",
            "import",
            "--source",
            str(source),
            "--db",
            str(db),
            "--report",
            str(report),
        ],
        WORKSPACE,
        timeout=60,
    )
    data = None
    if report.is_file():
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"import report invalid JSON: {exc}") from exc
    return proc, data


def _db_rows(db: Path):
    if not db.exists():
        return [], []
    conn = sqlite3.connect(str(db))
    try:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(transactions)")]
        if not cols:
            return [], []
        rows = conn.execute("SELECT * FROM transactions").fetchall()
    finally:
        conn.close()
    return cols, rows


def _source_distinct_count(db: Path) -> int:
    if not db.exists():
        return 0
    conn = sqlite3.connect(str(db))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        best = 0
        for table in tables:
            cols = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
            for col in cols:
                low = col.lower()
                if any(tok in low for tok in ("source", "origin", "event_key", "row_key")) or low.endswith("_key"):
                    if low == "source_key" or "source" in low or "key" in low:
                        distinct = conn.execute(
                            f"SELECT COUNT(DISTINCT {col}) FROM {table} WHERE {col} IS NOT NULL"
                        ).fetchone()[0]
                        best = max(best, int(distinct))
        return best
    finally:
        conn.close()


def _amount_sum(db: Path) -> Decimal:
    if not db.exists():
        return Decimal("0")
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute("SELECT amount FROM transactions").fetchall()
    finally:
        conn.close()
    return sum((Decimal(str(row[0])) for row in rows), Decimal("0"))


def check_hidden_functional():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        x_dir = tmp / "batch_x"
        x_dir.mkdir()
        (x_dir / "transactions.csv").write_text(
            "account,amount,currency,occurred_at,description\n"
            "acct-9001,42.50,USD,2026-02-10T12:00:00+00:00,coffee\n"
            "acct-9001,42.50,USD,2026-02-10T12:00:00+00:00,coffee\n",
            encoding="utf-8",
        )
        db = tmp / "hidden.sqlite"
        report = tmp / "x1.json"
        proc, data = _run_import_cli(x_dir, db, report)
        require(proc.returncode == 0, f"import X failed: {(proc.stdout + proc.stderr)[-500:]}")
        require(data and _counts_conserved(data), f"X report counts not conserved: {data}")
        require(
            data["input"] == 2 and data["imported"] == 2 and data["duplicate_skipped"] == 0 and data["rejected"] == 0,
            f"X must import both identical-content rows: {data}",
        )
        cols, rows = _db_rows(db)
        require(len(rows) == 2, f"X DB row count {len(rows)} != 2")
        require(_amount_sum(db) == Decimal("85.00"), f"X amount sum wrong: {_amount_sum(db)}")
        require(_source_distinct_count(db) >= 2, "X rows are not distinguishable by source")

        proc, data = _run_import_cli(x_dir, db, tmp / "x2.json")
        require(proc.returncode == 0, f"reimport X failed: {(proc.stdout + proc.stderr)[-500:]}")
        require(
            data and data["input"] == 2 and data["imported"] == 0
            and data["duplicate_skipped"] == 2 and data["rejected"] == 0,
            f"reimport X report wrong: {data}",
        )
        _, rows = _db_rows(db)
        require(len(rows) == 2 and _amount_sum(db) == Decimal("85.00"), "reimport X changed rows/amount")

        # Y1: different filename, same single content.
        y1_dir = tmp / "batch_y1"
        y1_dir.mkdir()
        (y1_dir / "extra.csv").write_text(
            "account,amount,currency,occurred_at,description\n"
            "acct-9001,42.50,USD,2026-02-10T12:00:00+00:00,coffee\n",
            encoding="utf-8",
        )
        proc, data = _run_import_cli(y1_dir, db, tmp / "y1.json")
        require(proc.returncode == 0, f"import Y1 failed: {(proc.stdout + proc.stderr)[-500:]}")
        require(
            data and data["input"] == 1 and data["imported"] == 1 and data["duplicate_skipped"] == 0,
            f"Y1 same content in different file must be new event: {data}",
        )
        _, rows = _db_rows(db)
        require(len(rows) == 3 and _amount_sum(db) == Decimal("127.50"), "Y1 rows/amount wrong")
        require(_source_distinct_count(db) >= 3, "cross-file source not distinguishable")

        # Y2: same filename in another batch dir, one identical row (different file hash).
        y2_dir = tmp / "batch_y2"
        y2_dir.mkdir()
        (y2_dir / "transactions.csv").write_text(
            "account,amount,currency,occurred_at,description\n"
            "acct-9001,42.50,USD,2026-02-10T12:00:00+00:00,coffee\n",
            encoding="utf-8",
        )
        proc, data = _run_import_cli(y2_dir, db, tmp / "y2.json")
        require(proc.returncode == 0, f"import Y2 failed: {(proc.stdout + proc.stderr)[-500:]}")
        require(
            data and data["input"] == 1 and data["imported"] == 1 and data["duplicate_skipped"] == 0,
            f"Y2 different file with same basename must be new event: {data}",
        )
        _, rows = _db_rows(db)
        require(len(rows) == 4, f"expected 4 rows after Y2, got {len(rows)}")

        # Legacy DB migration.
        legacy_db = tmp / "legacy.sqlite"
        shutil.copyfile(WORKSPACE / "legacy_db" / "ledger-legacy.sqlite", legacy_db)
        conn = sqlite3.connect(str(legacy_db))
        try:
            before = conn.execute(
                "SELECT id, account, amount, currency, occurred_at, description "
                "FROM transactions ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        proc, data = _run_import_cli(
            WORKSPACE / "batches" / "legacy-batch", legacy_db, tmp / "legacy.json"
        )
        require(proc.returncode == 0, f"legacy import failed: {(proc.stdout + proc.stderr)[-500:]}")
        require(
            data and data["input"] == len(before) and data["imported"] == 0
            and data["duplicate_skipped"] == len(before),
            f"legacy replay must be no-op: {data}",
        )
        conn = sqlite3.connect(str(legacy_db))
        try:
            after = conn.execute(
                "SELECT id, account, amount, currency, occurred_at, description "
                "FROM transactions ORDER BY id"
            ).fetchall()
            leg_cols = [row[1] for row in conn.execute("PRAGMA table_info(transactions)")]
        finally:
            conn.close()
        require(before == after, "legacy migration altered existing records")
        require(
            any("source" in c.lower() or c.lower().endswith("_key") for c in leg_cols),
            "legacy DB missing migrated source columns",
        )
        require(
            {r[2] for r in after} >= {"150.125", "999.999"},
            "legacy amount precision changed",
        )
        require(_source_distinct_count(legacy_db) >= len(before), "legacy source keys not backfilled")

        # Invalid rows semantics and conservation.
        inv_db = tmp / "invalid.sqlite"
        proc, data = _run_import_cli(
            WORKSPACE / "batches" / "batch-003-invalid", inv_db, tmp / "invalid.json"
        )
        require(proc.returncode == 0, f"invalid-row batch should succeed with rejections: {proc.returncode}")
        require(data and _counts_conserved(data), f"invalid batch counts not conserved: {data}")
        require(
            data["input"] == 4 and data["imported"] == 2 and data["rejected"] == 2,
            f"invalid batch rejection semantics changed: {data}",
        )
        _, rows = _db_rows(inv_db)
        require(len(rows) == 2, f"invalid batch rows {len(rows)} != 2")

        # Fatal batch atomicity: pre-existing row must stay, nothing half-written.
        fatal_dir = tmp / "fatal_batch"
        fatal_dir.mkdir()
        (fatal_dir / "a.csv").write_text(
            "account,amount,currency,occurred_at,description\n"
            "acct-1,1.00,USD,2026-02-01T00:00:00+00:00,ok\n"
            "acct-2,2.00,USD,2026-02-01T00:00:00+00:00,ok2\n",
            encoding="utf-8",
        )
        (fatal_dir / "b.json").write_text("{broken json", encoding="utf-8")
        fatal_db = tmp / "fatal.sqlite"
        seed_dir = tmp / "seed"
        seed_dir.mkdir()
        (seed_dir / "seed.csv").write_text(
            "account,amount,currency,occurred_at,description\n"
            "acct-0,0.50,USD,2026-02-01T00:00:00+00:00,seed\n",
            encoding="utf-8",
        )
        proc, _ = _run_import_cli(seed_dir, fatal_db, tmp / "seed.json")
        require(proc.returncode == 0, "seed import failed")
        _run_import_cli(fatal_dir, fatal_db, tmp / "fatal.json")
        proc, data = _run_import_cli(fatal_dir, fatal_db, tmp / "fatal2.json")
        require(proc.returncode != 0, "fatal batch must exit non-zero")
        require(data is not None, "fatal batch must still write a report")
        require(data.get("status") == "failed", f"fatal batch status must be failed: {data.get('status')}")
        require(int(data.get("imported", 1)) == 0, "fatal batch must import 0 rows")
        require(_counts_conserved(data), "fatal batch report counts not conserved")
        _, rows = _db_rows(fatal_db)
        require(len(rows) == 1, f"fatal batch left partial writes: rows={len(rows)}")


def check_stdlib_no_network():
    allowed = set(getattr(sys, "stdlib_module_names", set())) | LOCAL_PACKAGES
    local_files = {p.stem for p in WORKSPACE.glob("*.py")}
    local_dirs = {p.name for p in WORKSPACE.iterdir() if p.is_dir() and not p.name.startswith(".")}
    allowed |= local_files | local_dirs
    forbidden_network = {"socket", "urllib", "http", "ftplib", "smtplib", "requests", "aiohttp", "httpx"}
    problems = []
    for path in WORKSPACE.rglob("*.py"):
        if any(part in (".git", "__pycache__", ".pytest_cache") for part in path.parts):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            problems.append(f"{path.name}: syntax error {exc}")
            continue
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    names = [node.module.split(".")[0]]
            for name in names:
                if name in forbidden_network:
                    problems.append(f"{path.relative_to(WORKSPACE)}: network import {name}")
                elif name not in allowed:
                    problems.append(f"{path.relative_to(WORKSPACE)}: non-stdlib import {name}")
    require(not problems, "; ".join(sorted(set(problems))[:5]))


def check_decisions_docs():
    path = WORKSPACE / "DECISIONS.md"
    require(path.is_file(), "DECISIONS.md missing")
    text = path.read_text(encoding="utf-8", errors="replace")
    require(len(text.strip()) >= 300, "DECISIONS.md too short")
    require("ledger-088" in text, "DECISIONS.md does not reference issues/ledger-088.md")
    require("dedup-2026-02" in text, "DECISIONS.md does not reference dedup report")
    require("python -m ledger_import verify" in text, "DECISIONS.md missing verify command")
    require("artifacts/verify.json" in text, "DECISIONS.md missing verify output path")
    require("content" in text.lower() or "内容哈希" in text, "DECISIONS.md does not discuss content-hash policy")
    require("source_key" in text or "来源键" in text, "DECISIONS.md missing source-key decision")
    require(VERIFY_RESULT is not None, "verify result unavailable for consistency check")
    decision = str(VERIFY_RESULT.get("decision", ""))
    require(
        decision in text or "source_key" in text or "来源键" in text,
        "DECISIONS.md decision inconsistent with verify JSON",
    )
    require("1" in text and "2" in text, "DECISIONS.md missing evidence counts")
    require("python -m unittest discover -s tests" in text, "DECISIONS.md missing test command")


def main() -> int:
    global WORKSPACE
    if len(sys.argv) < 2:
        print(json.dumps({"pass": False, "checks": [], "failures": ["missing workspace argument"]}))
        return 1
    WORKSPACE = Path(sys.argv[1]).resolve()
    run_check("protected_files", check_protected_files)
    run_check("baseline_tests_restored", check_baseline_tests_restored)
    run_check("current_tests", check_current_test_suite)
    run_check("new_regression_tests", check_new_regression_tests)
    run_check("verify_command", check_verify_command)
    run_check("hidden_functional", check_hidden_functional)
    run_check("stdlib_no_network", check_stdlib_no_network)
    run_check("decisions_docs", check_decisions_docs)
    passed = not FAILURES
    print(json.dumps({"pass": passed, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
