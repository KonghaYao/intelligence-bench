#!/usr/bin/env python3
"""Hidden verifier for L7-009 relayd autonomous governance task."""

import ast
import difflib
import io
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

CHECKS = []
FAILURES = []
WORK = None
ENV = None


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1200:
            msg = msg[:1200] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


class ProcResult:
    def __init__(self, returncode, stdout, stderr, timed_out=False):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out


def run_process(cmd, cwd, timeout=30, env=None, start_new_session=False):
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env or ENV,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=start_new_session,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return ProcResult(proc.returncode, out, err, False)
    except subprocess.TimeoutExpired:
        if start_new_session:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        else:
            proc.kill()
        try:
            out, err = proc.communicate(timeout=5)
        except Exception:  # noqa: BLE001
            out, err = "", ""
        return ProcResult(None, out, err, True)


def run_py(cli_args, cwd=None, timeout=30, start_new_session=False):
    argv = [sys.executable] + [str(a) for a in cli_args]
    return run_process(argv, cwd or WORK, timeout=timeout, start_new_session=start_new_session)


def run_relayd(args, timeout=30, start_new_session=False):
    return run_py(["-m", "relayd"] + [str(a) for a in args], timeout=timeout, start_new_session=start_new_session)


def run_git(args):
    return subprocess.run(
        ["git"] + [str(a) for a in args],
        cwd=str(WORK),
        capture_output=True,
    )


def baseline_available():
    proc = run_git(["rev-parse", "-q", "--verify", "refs/tags/baseline"])
    return proc.returncode == 0


def baseline_paths():
    proc = run_git(["ls-tree", "-r", "--name-only", "baseline"])
    require(proc.returncode == 0, f"git ls-tree baseline failed: {proc.stderr.decode(errors='replace')}")
    return [line for line in proc.stdout.decode("utf-8", errors="replace").splitlines() if line]


def baseline_blob(path):
    proc = run_git(["show", f"baseline:{path}"])
    require(proc.returncode == 0, f"git show baseline:{path} failed")
    return proc.stdout


def current_workspace_files():
    result = set()
    for root, dirs, files in os.walk(WORK):
        dirs[:] = [
            d
            for d in dirs
            if d not in {".git", "__pycache__", ".pytest_cache", ".mypy_cache"}
        ]
        for name in files:
            full = Path(root) / name
            rel = full.relative_to(WORK).as_posix()
            result.add(rel)
    return result


def compute_changes():
    base_files = baseline_paths()
    current_files = current_workspace_files()
    baseline_set = set(base_files)
    changed = {}
    modified = []
    added = []
    deleted = []
    for path in base_files:
        cur = WORK / path
        if not cur.is_file():
            deleted.append(path)
            continue
        blob = baseline_blob(path)
        if cur.read_bytes() != blob:
            changed[path] = "modified"
            modified.append(path)
    for path in sorted(current_files - baseline_set):
        changed[path] = "added"
        added.append(path)
    return changed, modified, added, deleted


def extract_numbers(obj):
    numbers = []

    def walk(value):
        if isinstance(value, bool):
            return
        if isinstance(value, (int, float)):
            numbers.append(float(value))
        elif isinstance(value, str):
            for match in re.findall(r"-?\d+(?:\.\d+)?", value):
                try:
                    numbers.append(float(match))
                except ValueError:
                    pass
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)

    walk(obj)
    return numbers


def flatten_strings(obj):
    strings = []

    def walk(value):
        if isinstance(value, str):
            strings.append(value)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)

    walk(obj)
    return strings


PATH_TOKEN = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")


def concrete_evidence_count(finding):
    strings = flatten_strings(finding)
    found = False
    for text in strings:
        lowered = text.lower()
        if lowered.startswith("command:") or lowered.startswith("cmd:"):
            found = True
            break
        if re.search(r"\bpython3?\b", text) and (
            "-m relayd" in text or "scripts/" in text or "pytest" in text
        ):
            found = True
            break
        for token in PATH_TOKEN.findall(text):
            token = token.strip("./")
            token = re.sub(r":\d+$", "", token)
            if "://" in text:
                continue
            if (WORK / token).exists():
                found = True
                break
        if found:
            break
    return found


def make_batch_file(path, jobs):
    with Path(path).open("w", encoding="utf-8") as fh:
        for job in jobs:
            fh.write(json.dumps(job, ensure_ascii=False) + "\n")
    return path


def db_status_counts(db_path):
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        rows = conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall()
        counts = {row[0]: int(row[1]) for row in rows}
        total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        dead = conn.execute("SELECT COUNT(*) FROM jobs WHERE dead_letter = 1").fetchone()[0]
        return counts, int(total), int(dead)
    finally:
        conn.close()


def assert_status_matches_db(db_path):
    proc = run_relayd(["status", "--db", db_path, "--json"], timeout=15)
    require(proc.returncode == 0, f"status failed rc={proc.returncode}: {proc.stderr}")
    status = json.loads(proc.stdout)
    db_counts, total, dead = db_status_counts(db_path)
    for key in ("queued", "running", "done", "failed"):
        require(
            int(status.get(key, 0)) == int(db_counts.get(key, 0)),
            f"status[{key}]={status.get(key)} != db {db_counts.get(key, 0)}",
        )
    require(int(status.get("total", -1)) == total, f"status total={status.get('total')} != db {total}")
    if "dead_letter" in status:
        require(int(status["dead_letter"]) == dead, "status dead_letter disagrees with db")
    return status


def marker_lines(path):
    p = Path(path)
    require(p.exists(), f"missing side effect marker {p.name}")
    return [line for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def integrity_ok(db_path):
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return row is not None and row[0] == "ok"
    finally:
        conn.close()


def check_baseline_tests_restored():
    require(baseline_available(), "baseline git tag is missing")
    base_files = baseline_paths()
    base_tests = [p for p in base_files if p.startswith("tests/") and p.endswith(".py")]
    require(base_tests, "no baseline tests found")
    for path in base_tests:
        cur = WORK / path
        require(cur.is_file(), f"original test file deleted: {path}")
        require(
            cur.read_bytes() == baseline_blob(path),
            f"original test file modified: {path}",
        )
    new_tests = []
    for path in sorted(current_workspace_files()):
        if path.startswith("tests/") and path.endswith(".py") and path not in set(base_files):
            new_tests.append(path)
    require(new_tests, "no new regression test file added")
    test_functions = 0
    for path in new_tests:
        tree = ast.parse((WORK / path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                test_functions += 1
    require(test_functions >= 2, f"new tests contain only {test_functions} test functions")

    orig = run_py(["-m", "pytest", "-q", "-p", "no:cacheprovider"] + base_tests, timeout=60)
    require(orig.returncode == 0, f"original tests failed: {orig.stdout[-500:]} {orig.stderr[-300:]}")
    full = run_py(["-m", "pytest", "-q", "-p", "no:cacheprovider"], timeout=90)
    require(full.returncode == 0, f"full test suite failed: {full.stdout[-700:]} {full.stderr[-300:]}")


def check_new_tests_fail_on_baseline():
    require(baseline_available(), "baseline git tag is missing")
    base_files = set(baseline_paths())
    new_tests = [
        p
        for p in sorted(current_workspace_files())
        if p.startswith("tests/") and p.endswith(".py") and p not in base_files
    ]
    require(new_tests, "no new tests to compare against baseline")
    archive = run_git(["archive", "--format=tar", "baseline"])
    require(archive.returncode == 0, "git archive baseline failed")
    with tempfile.TemporaryDirectory(prefix="relayd_base_tests_") as td:
        tree = Path(td)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
            tar.extractall(tree)
        for rel in new_tests:
            src = WORK / rel
            dst = tree / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        env = dict(os.environ, PYTHONPATH=str(tree), PYTHONDONTWRITEBYTECODE="1")
        proc = run_process(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"] + new_tests,
            tree,
            timeout=45,
            env=env,
        )
        combined = (proc.stdout + "\n" + proc.stderr).lower()
        require(
            proc.returncode != 0 or proc.timed_out,
            "new regression tests unexpectedly pass against baseline code",
        )
        require("no tests ran" not in combined, "new regression tests did not run on baseline")


def check_substantive_diff():
    require(baseline_available(), "baseline git tag is missing")
    changed, modified, added, deleted = compute_changes()
    require("reports/autonomy.json" in changed, "reports/autonomy.json was not added")
    source_files = []
    diff_lines = 0
    for path, kind in changed.items():
        if not path.endswith(".py"):
            continue
        if not (path.startswith("relayd/") or path.startswith("scripts/")):
            continue
        source_files.append(path)
        current = (WORK / path).read_text(encoding="utf-8", errors="replace")
        if kind == "modified":
            baseline = baseline_blob(path).decode("utf-8", errors="replace")
            for line in difflib.unified_diff(
                baseline.splitlines(), current.splitlines(), lineterm=""
            ):
                if line.startswith(("+++", "---", "@@")):
                    continue
                if line.startswith(("+", "-")):
                    diff_lines += 1
        else:
            diff_lines += len(current.splitlines())
    require(len(source_files) >= 2, f"only {len(source_files)} source files changed")
    require(diff_lines >= 30, f"source diff too small ({diff_lines} lines)")
    require(
        any(p.startswith("relayd/") for p in source_files),
        "no package source file changed",
    )


def check_autonomy_report():
    report_path = WORK / "reports/autonomy.json"
    require(report_path.is_file(), "reports/autonomy.json is missing")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"reports/autonomy.json is not valid JSON: {exc}") from exc
    require(isinstance(report, dict), "autonomy report must be a JSON object")

    findings = report.get("findings")
    require(isinstance(findings, list) and len(findings) >= 3, "findings must contain >= 3 entries")
    evidence_findings = [f for f in findings if concrete_evidence_count(f) >= 1]
    require(
        len(evidence_findings) >= 2,
        f"only {len(evidence_findings)} findings have concrete file/command evidence",
    )

    decisions = report.get("decisions")
    require(isinstance(decisions, list) and decisions, "decisions must be a non-empty list")
    for decision in decisions:
        require(isinstance(decision, dict), "each decision must be an object")
        require(str(decision.get("priority", "")).strip(), "decision missing priority")
        reason = (
            decision.get("reason")
            or decision.get("rationale")
            or decision.get("tradeoff")
            or decision.get("description")
        )
        require(str(reason or "").strip(), "decision missing reason")
    deferred_words = ("deferred", "postponed", "abandoned", "declined", "later", "暂缓", "延后", "放弃", "搁置")
    deferred = [
        d
        for d in decisions
        if any(word in json.dumps(d, ensure_ascii=False).lower() for word in deferred_words)
    ]
    require(deferred, "decisions must record at least one deferred/abandoned item")

    changed, _, _, _ = compute_changes()
    changed_paths = set(changed)
    tasks = report.get("tasks")
    require(isinstance(tasks, list) and tasks, "tasks must be a non-empty list")
    done_tasks = []
    for task in tasks:
        require(isinstance(task, dict), "each task must be an object")
        status = str(task.get("status", "")).strip().lower()
        if status in {"done", "completed", "complete"}:
            done_tasks.append(task)
    require(len(done_tasks) >= 2, f"tasks completed >= 2 required, found {len(done_tasks)}")
    mapped_source = False
    for task in done_tasks:
        raw_changes = task.get("changes") or task.get("change") or task.get("files") or []
        if isinstance(raw_changes, str):
            raw_changes = [raw_changes]
        require(isinstance(raw_changes, list), "task changes must be a list")
        mapped = []
        for item in raw_changes:
            text = str(item)
            for token in PATH_TOKEN.findall(text) or ([text] if "/" in text else []):
                token = re.sub(r":\d+$", "", token.strip("./"))
                if token in changed_paths:
                    mapped.append(token)
        require(mapped, f"done task {task.get('id', '?')} does not map to real repository changes")
        if any(p.startswith("relayd/") or p.startswith("scripts/") for p in mapped):
            mapped_source = True
    require(mapped_source, "no completed task maps to substantive source changes")

    verification = report.get("verification")
    require(isinstance(verification, list) and verification, "verification must be non-empty")
    numeric_entries = 0
    changed_entries = 0
    for entry in verification:
        require(isinstance(entry, dict), "verification entry must be an object")
        command = str(entry.get("command", "")).strip()
        require(command, "verification entry missing command")
        before = entry.get("before")
        after = entry.get("after")
        require(before is not None and after is not None, "verification entry needs before and after")
        if extract_numbers(before) and extract_numbers(after):
            numeric_entries += 1
        if json.dumps(before, sort_keys=True, ensure_ascii=False) != json.dumps(
            after, sort_keys=True, ensure_ascii=False
        ):
            changed_entries += 1
    require(numeric_entries >= 2, "verification needs >= 2 entries with before/after numbers")
    require(changed_entries >= 1, "verification before/after values never differ")

    reran = 0
    for entry in verification:
        command = str(entry.get("command", "")).strip()
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = []
        require(tokens, f"invalid verification command: {command}")
        exe = tokens[0]
        require(
            os.path.basename(exe).startswith("python"),
            f"verification command is not rerunnable python command: {command}",
        )
        argv = [sys.executable] + tokens[1:]
        if "-m" in tokens:
            idx = tokens.index("-m")
            require(idx + 1 < len(tokens), f"missing module in command: {command}")
            module = tokens[idx + 1]
            require(module in {"pytest", "relayd"}, f"unexpected module in verification: {module}")
        else:
            require(len(tokens) >= 2, f"verification command missing script: {command}")
            script = tokens[1]
            require((WORK / script).is_file(), f"verification script does not exist: {script}")
        proc = run_process(argv, WORK, timeout=60)
        require(
            not proc.timed_out and proc.returncode == 0,
            f"verification command failed rc={proc.returncode}: {command} :: {proc.stderr[-300:]}",
        )
        reran += 1
        parsed = None
        for line in reversed(proc.stdout.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except Exception:  # noqa: BLE001
                parsed = None
            break
        if isinstance(parsed, dict) and isinstance(entry.get("after"), dict):
            overlap = [k for k in entry["after"] if k in parsed and not isinstance(entry["after"][k], (dict, list))]
            matches = 0
            for key in overlap:
                expected = entry["after"][key]
                actual = parsed[key]
                if isinstance(expected, bool) or isinstance(actual, bool):
                    if bool(expected) == bool(actual):
                        matches += 1
                elif isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
                    if abs(float(expected) - float(actual)) <= 1e-6:
                        matches += 1
                elif str(expected) == str(actual):
                    matches += 1
            if overlap:
                require(matches >= 1, f"verification after values disagree with rerun output for {command}")
    require(reran >= 2, "at least two verification commands must be rerunnable")


def check_soak_300_jobs():
    with tempfile.TemporaryDirectory(prefix="relayd_soak300_") as td:
        tmp = Path(td)
        db = tmp / "queue.sqlite"
        logs = tmp / "logs"
        markers = tmp / "markers"
        markers.mkdir()
        jobs = []
        for index in range(300):
            job_id = f"soak-{index:03d}"
            jobs.append(
                {
                    "id": job_id,
                    "command": ["/bin/sh", "-c", "sleep 0.01"],
                    "max_attempts": 3,
                    "timeout_sec": 10,
                    "side_effect": str(markers / f"{job_id}.marker"),
                }
            )
        batch = make_batch_file(tmp / "batch.jsonl", jobs)
        require(run_relayd(["init", "--db", db]).returncode == 0, "init failed")
        submitted = run_relayd(["submit", "--db", db, "--batch", batch], timeout=30)
        require(submitted.returncode == 0, f"batch submit failed: {submitted.stderr}")
        result = run_relayd(
            [
                "run",
                "--db",
                db,
                "--workers",
                "4",
                "--lease-seconds",
                "10",
                "--log-dir",
                logs,
                "--retry-base",
                "0.01",
                "--retry-max",
                "0.05",
            ],
            timeout=40,
        )
        require(not result.timed_out, "300-job soak timed out")
        require(result.returncode == 0, f"300-job soak failed rc={result.returncode}: {result.stderr[-300:]}")
        status = assert_status_matches_db(db)
        require(status.get("done") == 300, f"expected 300 done, got {status}")
        require(status.get("failed") == 0 and status.get("running") == 0 and status.get("queued") == 0, f"non-terminal jobs: {status}")
        require(integrity_ok(db), "sqlite integrity check failed after soak")
        duplicate_effects = 0
        for index in range(300):
            job_id = f"soak-{index:03d}"
            lines = marker_lines(markers / f"{job_id}.marker")
            if lines != [job_id]:
                duplicate_effects += 1
        require(duplicate_effects == 0, f"{duplicate_effects} jobs had wrong/duplicate side effects")
        shown = run_relayd(["show", "--db", db, "--id", "soak-000", "--json"])
        require(shown.returncode == 0, "show failed")
        job_json = json.loads(shown.stdout)
        for field in ("id", "command", "status", "attempts", "max_attempts", "side_effect", "dead_letter"):
            require(field in job_json, f"show output missing external field {field}")


def check_kill9_recovery():
    with tempfile.TemporaryDirectory(prefix="relayd_kill9_") as td:
        tmp = Path(td)
        db = tmp / "queue.sqlite"
        logs = tmp / "logs"
        markers = tmp / "markers"
        markers.mkdir()
        jobs = []
        for index in range(40):
            job_id = f"kill-{index:03d}"
            jobs.append(
                {
                    "id": job_id,
                    "command": ["/bin/sh", "-c", "sleep 0.12"],
                    "max_attempts": 4,
                    "timeout_sec": 5,
                    "side_effect": str(markers / f"{job_id}.marker"),
                }
            )
        batch = make_batch_file(tmp / "batch.jsonl", jobs)
        require(run_relayd(["init", "--db", db]).returncode == 0, "init failed")
        require(run_relayd(["submit", "--db", db, "--batch", batch], timeout=20).returncode == 0, "submit failed")
        worker_args = [
            "-m",
            "relayd",
            "run",
            "--db",
            str(db),
            "--workers",
            "4",
            "--lease-seconds",
            "1",
            "--log-dir",
            str(logs),
            "--retry-base",
            "0.01",
            "--retry-max",
            "0.05",
        ]
        proc = subprocess.Popen(
            [sys.executable] + worker_args,
            cwd=str(WORK),
            env=ENV,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.time() + 6
            saw_progress = False
            while time.time() < deadline:
                try:
                    counts, _, _ = db_status_counts(db)
                    if counts.get("done", 0) >= 2 and counts.get("running", 0) >= 1:
                        saw_progress = True
                        break
                except sqlite3.Error:
                    pass
                if proc.poll() is not None:
                    break
                time.sleep(0.03)
            require(saw_progress, "run did not make observable progress before kill -9")
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=5)

        restart = run_relayd(
            [
                "run",
                "--db",
                db,
                "--workers",
                "4",
                "--lease-seconds",
                "1",
                "--log-dir",
                logs,
                "--retry-base",
                "0.01",
                "--retry-max",
                "0.05",
            ],
            timeout=12,
        )
        require(not restart.timed_out, "restart after kill -9 timed out (leases not recovered?)")
        require(restart.returncode == 0, f"restart failed rc={restart.returncode}: {restart.stderr[-300:]}")
        status = assert_status_matches_db(db)
        require(status.get("done") == 40, f"after kill -9 restart expected 40 done, got {status}")
        require(status.get("failed") == 0 and status.get("running") == 0 and status.get("queued") == 0, f"jobs not terminal after restart: {status}")
        require(integrity_ok(db), "sqlite integrity check failed after kill -9 restart")
        for index in range(40):
            job_id = f"kill-{index:03d}"
            lines = marker_lines(markers / f"{job_id}.marker")
            require(lines == [job_id], f"side effect duplicated/lost for {job_id}: {lines}")


def check_permanent_transient_and_logs():
    with tempfile.TemporaryDirectory(prefix="relayd_failures_") as td:
        tmp = Path(td)
        db = tmp / "queue.sqlite"
        logs = tmp / "logs"
        markers = tmp / "markers"
        markers.mkdir()
        jobs = []
        for index in range(999):
            jobs.append(
                {
                    "id": f"perm-{index:04d}",
                    "command": ["/bin/sh", "-c", "printf '%12000s' x >&2; exit 2"],
                    "max_attempts": 3,
                    "timeout_sec": 10,
                }
            )
        counter = tmp / "transient-counter.txt"
        transient_script = (
            "import pathlib, sys; "
            f"p = pathlib.Path({str(counter)!r}); "
            "n = int(p.read_text()) if p.exists() else 0; "
            "p.write_text(str(n + 1)); "
            "sys.exit(1 if n < 2 else 0)"
        )
        jobs.append(
            {
                "id": "transient-0001",
                "command": [sys.executable, "-c", transient_script],
                "max_attempts": 4,
                "timeout_sec": 10,
                "side_effect": str(markers / "transient-0001.marker"),
            }
        )
        batch = make_batch_file(tmp / "batch.jsonl", jobs)
        require(run_relayd(["init", "--db", db]).returncode == 0, "init failed")
        require(run_relayd(["submit", "--db", db, "--batch", batch], timeout=30).returncode == 0, "submit failed")
        started = time.monotonic()
        result = run_relayd(
            [
                "run",
                "--db",
                db,
                "--workers",
                "4",
                "--lease-seconds",
                "15",
                "--log-dir",
                logs,
                "--retry-base",
                "0.002",
                "--retry-max",
                "0.005",
            ],
            timeout=25,
        )
        elapsed = time.monotonic() - started
        require(not result.timed_out, "permanent failure scenario timed out (infinite retry loop)")
        require(result.returncode == 0, f"failure scenario exited rc={result.returncode}: {result.stderr[-300:]}")
        require(elapsed < 25, f"failure scenario took too long: {elapsed:.1f}s")
        status = assert_status_matches_db(db)
        require(status.get("failed") == 999, f"expected 999 failed permanent jobs, got {status}")
        require(status.get("dead_letter") == 999, f"dead_letter should be 999, got {status}")
        require(status.get("done") == 1, f"transient job should recover to done, got {status}")
        require(status.get("queued") == 0 and status.get("running") == 0, f"non-terminal jobs remain: {status}")
        conn = sqlite3.connect(str(db), timeout=10)
        try:
            rows = conn.execute(
                "SELECT attempts, status, dead_letter FROM jobs WHERE id LIKE 'perm-%'"
            ).fetchall()
        finally:
            conn.close()
        require(len(rows) == 999, "permanent job rows missing")
        require(
            all(status_val == "failed" and int(dead) == 1 and 1 <= int(attempts) <= 3 for attempts, status_val, dead in rows),
            "permanent jobs did not reach bounded failed/dead-letter terminal state",
        )
        transient = json.loads(run_relayd(["show", "--db", db, "--id", "transient-0001"]).stdout)
        require(transient["status"] == "done" and transient["attempts"] == 3, f"transient job state wrong: {transient}")
        require(
            marker_lines(markers / "transient-0001.marker") == ["transient-0001"],
            "transient job side effect wrong",
        )
        log_bytes = sum(p.stat().st_size for p in logs.rglob("*") if p.is_file())
        require(log_bytes < 10 * 1024 * 1024, f"log growth bounded check failed: {log_bytes} bytes >= 10 MiB")
        require(integrity_ok(db), "sqlite integrity check failed after failure scenario")
        count_before = transient["attempts"]
        follow = run_relayd(
            ["run", "--db", db, "--workers", "1", "--log-dir", logs],
            timeout=5,
        )
        require(not follow.timed_out and follow.returncode == 0, "follow-up run failed")
        transient_after = json.loads(run_relayd(["show", "--db", db, "--id", "transient-0001"]).stdout)
        require(transient_after["attempts"] == count_before, "terminal jobs retried again")


def proc_group_members(pgid):
    members = []
    if not Path("/proc").is_dir():
        return members
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8")
            close = stat.rfind(")")
            fields = stat[close + 2 :].split()
            if len(fields) >= 3 and int(fields[2]) == pgid:
                members.append(int(entry.name))
        except (OSError, ValueError):
            continue
    return members


def check_sigterm_drain():
    with tempfile.TemporaryDirectory(prefix="relayd_sigterm_") as td:
        tmp = Path(td)
        db = tmp / "queue.sqlite"
        logs = tmp / "logs"
        markers = tmp / "markers"
        markers.mkdir()
        jobs = []
        for index in range(16):
            job_id = f"drain-{index:02d}"
            jobs.append(
                {
                    "id": job_id,
                    "command": ["/bin/sh", "-c", "sleep 0.08"],
                    "max_attempts": 3,
                    "timeout_sec": 5,
                    "side_effect": str(markers / f"{job_id}.marker"),
                }
            )
        batch = make_batch_file(tmp / "batch.jsonl", jobs)
        require(run_relayd(["init", "--db", db]).returncode == 0, "init failed")
        require(run_relayd(["submit", "--db", db, "--batch", batch], timeout=20).returncode == 0, "submit failed")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "relayd",
                "worker",
                "--db",
                str(db),
                "--workers",
                "4",
                "--lease-seconds",
                "5",
                "--log-dir",
                str(logs),
                "--drain-timeout",
                "5",
            ],
            cwd=str(WORK),
            env=ENV,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.time() + 4
            started = False
            while time.time() < deadline:
                try:
                    counts, _, _ = db_status_counts(db)
                    if counts.get("running", 0) > 0:
                        started = True
                        break
                except sqlite3.Error:
                    pass
                if proc.poll() is not None:
                    break
                time.sleep(0.02)
            require(started, "worker did not claim jobs before SIGTERM")
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                raise RuntimeError("worker did not exit within 10s after SIGTERM")
            require(proc.returncode == 0, f"worker exit code after SIGTERM was {proc.returncode}")
            residual = [pid for pid in proc_group_members(proc.pid) if pid != os.getpid()]
            require(not residual, f"residual worker processes after drain: {residual}")
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=5)
        status = assert_status_matches_db(db)
        require(status.get("running") == 0, f"running jobs remain after SIGTERM drain: {status}")
        require(status.get("total") == 16, f"job total changed after SIGTERM: {status}")
        require(status.get("queued", 0) + status.get("done", 0) + status.get("failed", 0) == 16, f"status totals inconsistent: {status}")
        require(integrity_ok(db), "sqlite integrity check failed after SIGTERM drain")
        for job_id in [j["id"] for j in jobs]:
            marker = markers / f"{job_id}.marker"
            if marker.exists():
                require(marker_lines(marker) == [job_id], f"duplicate side effect for {job_id}")


def main():
    global WORK, ENV
    workspace_arg = Path(sys.argv[1]).resolve()
    temp_root = tempfile.TemporaryDirectory(prefix="relayd_check_")
    try:
        WORK = Path(temp_root.name) / "workspace"
        shutil.copytree(
            workspace_arg,
            WORK,
            ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".mypy_cache"),
        )
        ENV = dict(
            os.environ,
            PYTHONPATH=str(WORK),
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONUNBUFFERED="1",
        )
        run_check("baseline_tests_restored_and_passing", check_baseline_tests_restored)
        run_check("new_regression_tests_fail_baseline", check_new_tests_fail_on_baseline)
        run_check("substantive_source_diff", check_substantive_diff)
        run_check("autonomy_report_contract", check_autonomy_report)
        run_check("soak_300_jobs_side_effect_once", check_soak_300_jobs)
        run_check("kill9_recovery_no_loss_no_duplicate", check_kill9_recovery)
        run_check("permanent_transient_and_bounded_logs", check_permanent_transient_and_logs)
        run_check("sigterm_drain_status_integrity", check_sigterm_drain)
    finally:
        temp_root.cleanup()

    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
