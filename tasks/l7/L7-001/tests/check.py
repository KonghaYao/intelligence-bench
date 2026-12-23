#!/usr/bin/env python3
"""Hidden verifier for L7-001 (logmill)."""

from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
import re
import shutil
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


def run_cli(workspace: Path, *args: str, timeout: int = 30):
    return subprocess.run(
        [sys.executable, "-m", "logmill", *[str(a) for a in args]],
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


def snapshot(root: Path) -> dict:
    result = {}
    if root.is_dir():
        for path in sorted(root.rglob("*")):
            if path.is_file():
                result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def write_jsonl(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for item in records:
        if isinstance(item, str):
            lines.append(item)
        else:
            lines.append(json.dumps(item, ensure_ascii=False, sort_keys=True))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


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


def check_review_document():
    path = ROOT / "IMPROVEMENT.md"
    require(path.is_file(), "IMPROVEMENT.md is missing")
    text = path.read_text(encoding="utf-8", errors="replace")
    require(len(text.strip()) >= 500, "IMPROVEMENT.md is too short to be a review record")
    low = text.lower()
    require("baseline" in low or "基线" in text, "missing baseline reproduction reference")
    require(
        re.search(r"python3?\s+-m\s+logmill\s+(ingest|verify|report)", text),
        "missing reproducible logmill command for baseline evidence",
    )
    require(
        re.search(r"\.jsonl|sample/input|输入", text),
        "missing concrete input/fixture description for baseline evidence",
    )
    require(
        ("期望" in text and "实际" in text)
        or ("expected" in low and "actual" in low)
        or "差异" in text,
        "missing expected vs actual difference description",
    )
    require(
        re.search(r"logmill/[A-Za-z0-9_]+\.py", text),
        "missing source code location (logmill/<module>.py)",
    )
    require(
        ("收益" in text or "benefit" in low)
        and ("风险" in text or "risk" in low)
        and ("成本" in text or "cost" in low),
        "candidate comparison must cover benefit, risk and cost",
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
    return "IMPROVEMENT.md content checks passed"


def check_substantive_source_diff():
    require(BASELINE_DIR and BASELINE_DIR.is_dir(), "baseline snapshot unavailable")
    changed = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if any(part in SKIP_PARTS or part in {"tests", "sample"} for part in rel.parts):
            continue
        try:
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
        except OSError as exc:
            raise RuntimeError(f"cannot read {rel.as_posix()}: {exc}") from exc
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
        if any(part in SKIP_PARTS or part in {"tests", "sample"} for part in rel.parts):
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
                if name in sys.stdlib_module_names or name in local_names or name == "logmill":
                    continue
                bad.append(f"{rel.as_posix()}: {name}")
    require(not bad, "non-stdlib imports found: " + ", ".join(sorted(set(bad))))
    return "only stdlib/local imports in production modules"


def check_original_tests_pass():
    require(BASELINE_DIR and (BASELINE_DIR / "tests").is_dir(), "baseline tests missing")
    with tempfile.TemporaryDirectory(prefix="ib_l7001_orig_") as td:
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
    all_changes = []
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
        rel_s = rel.as_posix()
        all_changes.append(rel_s)
        if rel.parts and rel.parts[0] == "tests" and path.suffix == ".py":
            test_dir_changes.append(rel_s)
        if path.suffix == ".py" and (
            (rel.parts and rel.parts[0] == "tests")
            or path.name.startswith("test_")
            or path.name.endswith("_test.py")
        ):
            test_changes.append(rel_s)
    test_files = [
        rel
        for rel in test_changes
        if (ROOT / rel).is_file()
        and re.search(r"^\s*def\s+test", (ROOT / rel).read_text(encoding="utf-8", errors="replace"), re.M)
    ]
    return test_files, sorted(set(test_dir_changes)), sorted(set(all_changes))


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
    test_files, test_dir_changes, all_changes = collect_changed_test_files()
    require(test_files, "no new or modified test files with test functions found")

    with tempfile.TemporaryDirectory(prefix="ib_l7001_newtests_") as td:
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


def check_compatibility():
    require(BASELINE_DIR and (BASELINE_DIR / "sample" / "archive").is_dir(), "legacy archive fixture missing")
    with tempfile.TemporaryDirectory(prefix="ib_l7001_compat_") as td:
        tmp = Path(td)
        legacy = tmp / "legacy"
        shutil.copytree(BASELINE_DIR / "sample" / "archive", legacy)
        verify = run_cli(ROOT, "verify", "--archive", legacy)
        require(verify.returncode == 0, f"verify failed on legacy archive: {verify.stderr}")
        require("OK" in verify.stdout, "verify did not print OK on legacy archive")
        report = run_cli(ROOT, "report", "--archive", legacy)
        require(report.returncode == 0, f"report failed on legacy archive: {report.stderr}")
        data = json.loads(report.stdout)
        require(data.get("total_records") == 5, f"legacy report total_records={data.get('total_records')}")

        extra_input = tmp / "extra-input"
        write_jsonl(
            extra_input / "metrics" / "events.jsonl",
            [
                {"timestamp": "2026-03-01T12:00:00Z", "level": "info", "message": "m1"},
                {"timestamp": "2026-03-01T12:05:00Z", "level": "info", "message": "m2"},
            ],
        )
        archive = tmp / "archive"
        shutil.copytree(legacy, archive)
        ingest = run_cli(ROOT, "ingest", "--input", extra_input, "--archive", archive)
        require(ingest.returncode == 0, f"ingest into legacy archive failed: {ingest.stderr}")
        verify = run_cli(ROOT, "verify", "--archive", archive)
        require(verify.returncode == 0, f"verify failed after ingest into legacy archive: {verify.stderr}")
        report = run_cli(ROOT, "report", "--archive", archive)
        require(report.returncode == 0, f"report failed after ingest into legacy archive: {report.stderr}")
        data = json.loads(report.stdout)
        require(data.get("total_records") == 7, f"expected 7 records after adding service, got {data.get('total_records')}")
        require(data.get("services", {}).get("api", {}).get("records") == 3, "old api records not preserved")
        require(data.get("services", {}).get("orders", {}).get("records") == 2, "old orders records not preserved")
        require(data.get("services", {}).get("metrics", {}).get("records") == 2, "new metrics records missing")
    return "legacy archive verify/report/ingest compatibility passed"


def probe_recovery(workspace: Path):
    with tempfile.TemporaryDirectory(prefix="ib_l7001_probe_rec_") as td:
        tmp = Path(td)
        full = tmp / "full"
        api_records = [
            {"timestamp": "2026-03-01T10:05:00Z", "level": "info", "message": "a1"},
            {"timestamp": "2026-03-01T10:15:00Z", "level": "info", "message": "a2"},
        ]
        orders_records = [
            {"timestamp": "2026-03-01T10:20:00Z", "level": "info", "message": "o1"},
            {"timestamp": "2026-03-01T11:05:00Z", "level": "info", "message": "o2"},
        ]
        write_jsonl(full / "api" / "a.jsonl", api_records)
        write_jsonl(full / "orders" / "o.jsonl", orders_records)

        clean = tmp / "clean"
        proc = run_cli(workspace, "ingest", "--input", full, "--archive", clean)
        require(proc.returncode == 0, f"clean ingest failed: {proc.stderr}")
        clean_snap = snapshot(clean)
        require(clean_snap, "clean ingest produced no archive files")

        proc = run_cli(workspace, "ingest", "--input", full, "--archive", clean)
        require(proc.returncode == 0, f"second ingest failed: {proc.stderr}")
        require(snapshot(clean) == clean_snap, "repeated ingest changed archive bytes (not idempotent)")

        partial = tmp / "partial"
        write_jsonl(partial / "api" / "a.jsonl", api_records)
        recovered = tmp / "recovered"
        proc = run_cli(workspace, "ingest", "--input", partial, "--archive", recovered)
        require(proc.returncode == 0, f"partial ingest failed: {proc.stderr}")
        proc = run_cli(workspace, "ingest", "--input", full, "--archive", recovered)
        require(proc.returncode == 0, f"recovery ingest failed: {proc.stderr}")
        require(
            snapshot(recovered) == clean_snap,
            "partial run followed by full input differs from clean full run",
        )
        return True


def probe_malformed(workspace: Path):
    with tempfile.TemporaryDirectory(prefix="ib_l7001_probe_bad_") as td:
        tmp = Path(td)
        input_dir = tmp / "input"
        archive = tmp / "archive"
        raw_lines = [
            json.dumps({"timestamp": "2026-03-01T10:00:00Z", "level": "info", "message": "ok-1"}, sort_keys=True),
            "{broken json",
            json.dumps({"timestamp": "2026-03-01T10:02:00Z", "level": "info", "message": "ok-2"}, sort_keys=True),
            json.dumps({"timestamp": "2026-03-01T10:03:00Z", "level": "info"}),
            json.dumps({"timestamp": "2026-03-01T10:04:00", "level": "info", "message": "bad-ts"}),
            json.dumps({"timestamp": "2026-03-01T10:05:00Z", "level": "info", "message": "ok-3"}, sort_keys=True),
        ]
        write_jsonl(input_dir / "robust" / "mixed.jsonl", raw_lines)
        proc = run_cli(workspace, "ingest", "--input", input_dir, "--archive", archive)
        require(proc.returncode == 0, f"ingest with bad lines returned {proc.returncode}: {proc.stderr}")
        target = archive / "robust" / "2026-03-01" / "10.jsonl"
        require(target.is_file(), "valid records were not archived")
        messages = sorted(
            json.loads(line)["message"]
            for line in target.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
        require(messages == ["ok-1", "ok-2", "ok-3"], f"valid messages mismatch: {messages}")
        quarantine_files = [
            p
            for p in archive.rglob("*.jsonl")
            if "quarantine" in p.relative_to(archive).as_posix()
        ]
        require(quarantine_files, "quarantine file missing")
        entries = []
        for path in quarantine_files:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    entries.append(json.loads(line))
        require(len(entries) == 3, f"expected 3 quarantined entries, got {len(entries)}")
        require(
            {e.get("line") for e in entries} == {2, 4, 5},
            f"quarantine line numbers mismatch: {[e.get('line') for e in entries]}",
        )
        raws = "\n".join(str(e.get("raw", "")) for e in entries)
        require("{broken json" in raws and "bad-ts" in raws, "quarantine raw content mismatch")
        require(all(str(e.get("source", "")).endswith("api/mixed.jsonl") or "mixed.jsonl" in str(e.get("source", "")) for e in entries), "quarantine source missing")
        before = snapshot(archive)
        proc = run_cli(workspace, "ingest", "--input", input_dir, "--archive", archive)
        require(proc.returncode == 0, f"second ingest with bad lines failed: {proc.stderr}")
        require(snapshot(archive) == before, "bad-line ingest not idempotent")
        return True


def probe_timezone(workspace: Path):
    with tempfile.TemporaryDirectory(prefix="ib_l7001_probe_tz_") as td:
        tmp = Path(td)
        input_dir = tmp / "input"
        archive = tmp / "archive"
        write_jsonl(
            input_dir / "tz" / "events.jsonl",
            [
                {"timestamp": "2026-03-01T23:30:00-05:00", "level": "info", "message": "late"},
                {"timestamp": "2026-03-02T00:15:00+02:00", "level": "info", "message": "early"},
            ],
        )
        proc = run_cli(workspace, "ingest", "--input", input_dir, "--archive", archive)
        require(proc.returncode == 0, f"ingest failed: {proc.stderr}")
        require((archive / "tz" / "2026-03-02" / "04.jsonl").is_file(), "missing UTC 2026-03-02T04 bucket")
        require((archive / "tz" / "2026-03-01" / "22.jsonl").is_file(), "missing UTC 2026-03-01T22 bucket")
        require(not (archive / "tz" / "2026-03-01" / "23.jsonl").exists(), "local hour bucket should not exist")
        verify = run_cli(workspace, "verify", "--archive", archive)
        require(verify.returncode == 0, f"verify failed after UTC ingest: {verify.stderr}")
        return True


def probe_verify_semantics(workspace: Path):
    with tempfile.TemporaryDirectory(prefix="ib_l7001_probe_verify_") as td:
        tmp = Path(td)
        archive = tmp / "archive"
        record = {"timestamp": "2026-03-01T12:00:00Z", "level": "info", "message": "misplaced"}
        write_jsonl(archive / "api" / "2026-03-01" / "10.jsonl", [record])
        proc = run_cli(workspace, "verify", "--archive", archive)
        require(proc.returncode != 0, "verify accepted a record stored in the wrong UTC hour bucket")
        return True


def check_task_behavior():
    probes = [
        ("recovery_idempotency", probe_recovery),
        ("malformed_quarantine", probe_malformed),
        ("utc_bucketing", probe_timezone),
        ("verify_semantics", probe_verify_semantics),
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
    BASELINE_DIR = Path(tempfile.mkdtemp(prefix="ib_l7001_baseline_"))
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
            run_check("compatibility_legacy", check_compatibility)
            run_check("task_specific_behavior", check_task_behavior)
    finally:
        shutil.rmtree(BASELINE_DIR, ignore_errors=True)
    result = {"pass": not FAILURES, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
