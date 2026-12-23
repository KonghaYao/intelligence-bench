#!/usr/bin/env python3
"""Hidden verifier for L7-011 tidepool autonomous governance task."""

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
from datetime import datetime, timedelta, timezone
from pathlib import Path

CHECKS = []
FAILURES = []
WORK = None
ENV = None
TS_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"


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


def run_process(cmd, cwd, timeout=60, env=None, start_new_session=False):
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


def run_py(cli_args, cwd=None, timeout=60, start_new_session=False, env=None):
    argv = [sys.executable] + [str(a) for a in cli_args]
    return run_process(argv, cwd or WORK, timeout=timeout, start_new_session=start_new_session, env=env)


def run_tidepool(args, timeout=60, env=None, cwd=None):
    return run_py(["-m", "tidepool"] + [str(a) for a in args], timeout=timeout, env=env, cwd=cwd)


def run_git(args):
    return subprocess.run(
        ["git"] + [str(a) for a in args],
        cwd=str(WORK),
        capture_output=True,
    )


def baseline_available():
    return run_git(["rev-parse", "-q", "--verify", "refs/tags/baseline"]).returncode == 0


def baseline_paths():
    proc = run_git(["ls-tree", "-r", "--name-only", "baseline"])
    require(proc.returncode == 0, "git ls-tree baseline failed")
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
            result.add(full.relative_to(WORK).as_posix())
    return result


def compute_changes():
    base_files = baseline_paths()
    current_files = current_workspace_files()
    baseline_set = set(base_files)
    changed = {}
    for path in base_files:
        cur = WORK / path
        if not cur.is_file():
            continue
        if cur.read_bytes() != baseline_blob(path):
            changed[path] = "modified"
    for path in sorted(current_files - baseline_set):
        changed[path] = "added"
    return changed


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


def concrete_evidence_count(item):
    for text in flatten_strings(item):
        lowered = text.lower()
        if lowered.startswith("command:") or lowered.startswith("cmd:"):
            return True
        if re.search(r"\bpython3?\b", text) and (
            "-m tidepool" in text or "scripts/" in text or "pytest" in text
        ):
            return True
        for token in PATH_TOKEN.findall(text):
            token = re.sub(r":\d+$", "", token.strip("./"))
            if "://" in text:
                continue
            if (WORK / token).exists():
                return True
    return False


def parse_utc(text):
    value = text.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_utc(dt):
    return dt.astimezone(timezone.utc).strftime(TS_FMT)


def bucket_of(dt):
    utc = dt.astimezone(timezone.utc)
    floored = utc.replace(minute=(utc.minute // 5) * 5, second=0, microsecond=0)
    return fmt_utc(floored)


def expected_from_events(events):
    buckets = {}
    days = {}
    for event in events:
        dt = parse_utc(event["ts"])
        metric = event["metric"]
        value = float(event["value"])
        key = (bucket_of(dt), metric)
        slot = buckets.setdefault(key, [0, 0.0])
        slot[0] += 1
        slot[1] += value
        day = dt.date().isoformat()
        dslot = days.setdefault(day, [0, 0.0])
        dslot[0] += 1
        dslot[1] += value
    return buckets, days


def close_sum(a, b):
    return abs(float(a) - float(b)) <= 1e-6 * max(1.0, abs(float(a)), abs(float(b)))


def compare_buckets(actual, expected, label):
    expected_list = [
        {
            "bucket_start": key[0],
            "metric": key[1],
            "event_count": val[0],
            "value_sum": val[1],
        }
        for key, val in sorted(expected.items())
    ]
    require(len(actual) == len(expected_list), f"{label}: bucket count {len(actual)} != {len(expected_list)}")
    for got, want in zip(actual, expected_list):
        require(
            got.get("bucket_start") == want["bucket_start"]
            and got.get("metric") == want["metric"]
            and int(got.get("event_count", -1)) == want["event_count"]
            and close_sum(got.get("value_sum", 0), want["value_sum"]),
            f"{label}: bucket mismatch {got} != {want}",
        )


def compare_days(actual, expected, label):
    expected_list = [
        {"day": day, "event_count": val[0], "value_sum": val[1]}
        for day, val in sorted(expected.items())
    ]
    require(len(actual) == len(expected_list), f"{label}: day count {len(actual)} != {len(expected_list)}")
    for got, want in zip(actual, expected_list):
        require(
            got.get("day") == want["day"]
            and int(got.get("event_count", -1)) == want["event_count"]
            and close_sum(got.get("value_sum", 0), want["value_sum"]),
            f"{label}: day mismatch {got} != {want}",
        )


def read_events(path):
    events = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(json.loads(line))
    return events


def write_events(path, events):
    Path(path).write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n",
        encoding="utf-8",
    )
    return path


def db_rows(db, sql, params=()):
    conn = sqlite3.connect(str(db), timeout=15)
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def canonical_state(db, from_ts, to_ts, from_day, to_day):
    raw = db_rows(
        db,
        "SELECT event_id, gateway, ts, ts_utc, metric, value, batch_id FROM raw_events ORDER BY event_id, ts_utc, metric, value",
    )
    agg = db_rows(
        db,
        "SELECT bucket_start, metric, event_count, value_sum FROM aggregates ORDER BY bucket_start, metric",
    )
    buckets = json.loads(
        run_tidepool(
            ["query", "buckets", "--db", db, "--from", from_ts, "--to", to_ts, "--json"]
        ).stdout
    )
    daily = json.loads(
        run_tidepool(
            ["query", "daily", "--db", db, "--from", from_day, "--to", to_day, "--json"]
        ).stdout
    )
    return (
        [(r[0], r[1], r[2], r[3], r[4], round(float(r[5]), 6), r[6]) for r in raw],
        [(r[0], r[1], int(r[2]), round(float(r[3]), 6)) for r in agg],
        buckets,
        daily,
    )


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
    base_set = set(base_files)
    new_tests = [
        p
        for p in sorted(current_workspace_files())
        if p.startswith("tests/") and p.endswith(".py") and p not in base_set
    ]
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
    with tempfile.TemporaryDirectory(prefix="tidepool_base_tests_") as td:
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
            timeout=60,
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
    changed = compute_changes()
    require("reports/autonomy.json" in changed, "reports/autonomy.json was not added")
    source_files = []
    diff_lines = 0
    for path, kind in changed.items():
        if not path.endswith(".py"):
            continue
        if not (path.startswith("tidepool/") or path.startswith("scripts/")):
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
    require(diff_lines >= 40, f"source diff too small ({diff_lines} lines)")
    require(
        any(p.startswith("tidepool/") for p in source_files),
        "no package source file changed",
    )


def check_snapshot_unchanged():
    require(baseline_available(), "baseline git tag is missing")
    snapshot_files = [
        p for p in baseline_paths() if p.startswith("var/snapshot/")
    ]
    require("var/snapshot/events.jsonl" in snapshot_files, "snapshot events.jsonl missing")
    require("var/snapshot/manifest.json" in snapshot_files, "snapshot manifest.json missing")
    for path in snapshot_files:
        cur = WORK / path
        require(cur.is_file(), f"snapshot file deleted: {path}")
        require(cur.read_bytes() == baseline_blob(path), f"snapshot file modified: {path}")
    manifest = json.loads((WORK / "var/snapshot/manifest.json").read_text(encoding="utf-8"))
    import hashlib

    data = (WORK / "var/snapshot/events.jsonl").read_bytes()
    require(hashlib.sha256(data).hexdigest() == manifest.get("sha256"), "snapshot sha256 mismatch")
    require(len(data.decode("utf-8").splitlines()) == int(manifest.get("lines", -1)), "snapshot line count mismatch")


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
    evidence_findings = [f for f in findings if concrete_evidence_count(f)]
    require(
        len(evidence_findings) >= 2,
        f"only {len(evidence_findings)} findings cite concrete files/queries/commands",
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

    changed = compute_changes()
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
            candidates = PATH_TOKEN.findall(text) or ([text] if "/" in text else [])
            for token in candidates:
                token = re.sub(r":\d+$", "", token.strip("./"))
                if token in changed_paths:
                    mapped.append(token)
        require(mapped, f"done task {task.get('id', '?')} does not map to real repository changes")
        if any(p.startswith("tidepool/") or p.startswith("scripts/") for p in mapped):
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
        require(
            os.path.basename(tokens[0]).startswith("python"),
            f"verification command is not rerunnable python command: {command}",
        )
        argv = [sys.executable] + tokens[1:]
        if "-m" in tokens:
            idx = tokens.index("-m")
            require(idx + 1 < len(tokens), f"missing module in command: {command}")
            module = tokens[idx + 1]
            require(module in {"pytest", "tidepool"}, f"unexpected module in verification: {module}")
            timeout = 90
        else:
            require(len(tokens) >= 2, f"verification command missing script: {command}")
            script = tokens[1]
            require((WORK / script).is_file(), f"verification script does not exist: {script}")
            timeout = 90 if "bench_query" in script else 60
        proc = run_process(argv, WORK, timeout=timeout)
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
            overlap = [
                k
                for k in entry["after"]
                if k in parsed and not isinstance(entry["after"][k], (dict, list))
            ]
            matches = 0
            for key in overlap:
                expected = entry["after"][key]
                actual = parsed[key]
                if isinstance(expected, bool) or isinstance(actual, bool):
                    if bool(expected) == bool(actual):
                        matches += 1
                elif isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
                    if abs(float(expected) - float(actual)) <= max(1e-6, abs(float(expected)) * 0.05):
                        matches += 1
                elif str(expected) == str(actual):
                    matches += 1
            if overlap:
                require(matches >= 1, f"verification after values disagree with rerun output for {command}")
    require(reran >= 2, "at least two verification commands must be rerunnable")


def make_events(start_day=1):
    events = []
    metrics = ("temp", "humidity", "voltage")
    offsets = [("Z", 0), ("+08:00", 8), ("-05:00", -5)]
    for index in range(120):
        event_id = f"ind-{index:04d}"
        day = 1 + (index % 2)
        hour = (index * 7) % 24
        minute = (index * 13) % 60
        second = (index * 17) % 60
        suffix, offset_hours = offsets[index % 3]
        dt_utc = datetime(2025, 6, day, hour, minute, second, tzinfo=timezone.utc)
        if offset_hours == 0:
            ts = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            local = dt_utc + timedelta(hours=offset_hours)
            ts = local.strftime(f"%Y-%m-%dT%H:%M:%S{'+' if offset_hours > 0 else '-'}{abs(offset_hours):02d}:00")
        events.append(
            {
                "event_id": event_id,
                "gateway": f"gw-{(index % 5) + 1:02d}",
                "ts": ts,
                "metric": metrics[index % 3],
                "value": round(1.0 + (index % 23) * 0.5, 2),
            }
        )
    return events


def check_idempotent_replay_and_interruption():
    with tempfile.TemporaryDirectory(prefix="tidepool_idem_") as td:
        tmp = Path(td)
        events = make_events()
        batch = write_events(tmp / "batch.jsonl", events)
        from_ts, to_ts = "2025-06-01T00:00:00Z", "2025-06-05T00:00:00Z"
        from_day, to_day = "2025-06-01", "2025-06-05"

        db_a = tmp / "a.sqlite"
        assert run_tidepool(["migrate", "--db", db_a]).returncode == 0
        first = run_tidepool(["ingest", "--db", db_a, "--input", batch, "--batch-id", "batch-1"])
        require(first.returncode == 0, f"ingest failed: {first.stderr}")
        state_a = canonical_state(db_a, from_ts, to_ts, from_day, to_day)

        db_b = tmp / "b.sqlite"
        assert run_tidepool(["migrate", "--db", db_b]).returncode == 0
        b_first = run_tidepool(["ingest", "--db", db_b, "--input", batch, "--batch-id", "batch-1"])
        require(b_first.returncode == 0, f"ingest B failed: {b_first.stderr}")
        state_b1 = canonical_state(db_b, from_ts, to_ts, from_day, to_day)
        require(state_b1 == state_a, "first import on two databases differs")
        b_second = run_tidepool(["ingest", "--db", db_b, "--input", batch, "--batch-id", "batch-1"])
        require(b_second.returncode == 0, f"repeat ingest failed: {b_second.stderr}")
        summary = json.loads(b_second.stdout)
        require(summary.get("status") == "duplicate" and int(summary.get("inserted", -1)) == 0, f"repeat ingest not idempotent: {summary}")
        state_b2 = canonical_state(db_b, from_ts, to_ts, from_day, to_day)
        require(state_b2 == state_a, "repeated batch changed raw counts/aggregates/reports")

        buckets_expected, days_expected = expected_from_events(events)
        compare_buckets(state_b2[2]["buckets"], buckets_expected, "idempotent query buckets")
        compare_days(state_b2[3]["days"], days_expected, "idempotent query daily")
        check_b = run_tidepool(["check", "--db", db_b])
        require(check_b.returncode == 0, f"check failed after idempotent import: {check_b.stdout}")

        # Simulated interrupted import + retry.
        large_events = []
        base_dt = datetime(2025, 7, 1, 0, 0, 0, tzinfo=timezone.utc)
        for index in range(3000):
            dt = base_dt + timedelta(seconds=index * 10)
            suffix_hours = [0, 8, -5][index % 3]
            if suffix_hours == 0:
                ts = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            else:
                local = dt + timedelta(hours=suffix_hours)
                ts = local.strftime(f"%Y-%m-%dT%H:%M:%S{'+' if suffix_hours > 0 else '-'}{abs(suffix_hours):02d}:00")
            large_events.append(
                {
                    "event_id": f"int-{index:05d}",
                    "gateway": "gw-01",
                    "ts": ts,
                    "metric": "temp" if index % 2 == 0 else "humidity",
                    "value": round(1.0 + (index % 50) * 0.25, 2),
                }
            )
        large_file = write_events(tmp / "large.jsonl", large_events)
        db_c = tmp / "c.sqlite"
        assert run_tidepool(["migrate", "--db", db_c]).returncode == 0
        cmd = [
            sys.executable,
            "-m",
            "tidepool",
            "ingest",
            "--db",
            str(db_c),
            "--input",
            str(large_file),
            "--batch-id",
            "interrupt-1",
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(WORK),
            env=ENV,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        killed = False
        try:
            deadline = time.time() + 10
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    count = db_rows(db_c, "SELECT COUNT(*) FROM raw_events")[0][0]
                except sqlite3.Error:
                    count = None
                if count is not None and 0 < count < len(large_events):
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5)
                    killed = True
                    break
                time.sleep(0.005)
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
                killed = True
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                proc.wait(timeout=5)

        count_after_interrupt = db_rows(db_c, "SELECT COUNT(*) FROM raw_events")[0][0]
        require(
            count_after_interrupt in (0, len(large_events)),
            f"interrupted import left partial rows: {count_after_interrupt} of {len(large_events)}",
        )
        batch_rows = db_rows(db_c, "SELECT COUNT(*) FROM batches")[0][0]
        if count_after_interrupt == 0:
            require(batch_rows == 0, "interrupted import left partial batch metadata")
        else:
            require(batch_rows == 1, "completed interrupted import missing batch metadata")

        retry = run_tidepool(["ingest", "--db", db_c, "--input", large_file, "--batch-id", "interrupt-1"], timeout=60)
        require(retry.returncode == 0, f"retry after interrupted import failed: {retry.stderr}")
        final_count = db_rows(db_c, "SELECT COUNT(*) FROM raw_events")[0][0]
        require(final_count == len(large_events), f"retry count {final_count} != {len(large_events)}")
        unique_count = db_rows(db_c, "SELECT COUNT(DISTINCT event_id) FROM raw_events")[0][0]
        require(unique_count == len(large_events), "retry introduced duplicate event_ids")
        large_buckets, large_days = expected_from_events(large_events)
        conn = sqlite3.connect(str(db_c))
        conn.row_factory = sqlite3.Row
        try:
            stored = {
                (row["bucket_start"], row["metric"]): (int(row["event_count"]), float(row["value_sum"]))
                for row in conn.execute("SELECT bucket_start, metric, event_count, value_sum FROM aggregates")
            }
            ts_utc_rows = conn.execute("SELECT event_id, ts, ts_utc FROM raw_events").fetchall()
        finally:
            conn.close()
        require(set(stored) == set(large_buckets), "interrupted retry aggregate buckets mismatch")
        for key, expected in large_buckets.items():
            require(
                stored[key][0] == expected[0] and close_sum(stored[key][1], expected[1]),
                f"interrupted retry aggregate mismatch for {key}",
            )
        ts_lookup = {event["event_id"]: fmt_utc(parse_utc(event["ts"])) for event in large_events}
        for row in ts_utc_rows:
            require(row["ts_utc"] == ts_lookup[row["event_id"]], f"wrong ts_utc stored for {row['event_id']}")
        q_buckets = json.loads(
            run_tidepool(
                ["query", "buckets", "--db", db_c, "--from", "2025-07-01T00:00:00Z", "--to", "2025-07-03T00:00:00Z", "--json"]
            ).stdout
        )
        compare_buckets(q_buckets["buckets"], large_buckets, "interrupted retry query buckets")
        q_daily = json.loads(
            run_tidepool(
                ["query", "daily", "--db", db_c, "--from", "2025-07-01", "--to", "2025-07-03", "--json"]
            ).stdout
        )
        compare_days(q_daily["days"], large_days, "interrupted retry query daily")
        check_c = run_tidepool(["check", "--db", db_c])
        require(check_c.returncode == 0, f"check failed after interrupted retry: {check_c.stdout}")


def check_late_events_and_timezone():
    with tempfile.TemporaryDirectory(prefix="tidepool_late_") as td:
        tmp = Path(td)
        db = tmp / "late.sqlite"
        assert run_tidepool(["migrate", "--db", db]).returncode == 0
        base_events = [
            {"event_id": "e1", "gateway": "gw-01", "ts": "2025-04-01T23:52:00-05:00", "metric": "temp", "value": 10.0},
            {"event_id": "e2", "gateway": "gw-01", "ts": "2025-04-02T05:05:00Z", "metric": "temp", "value": 5.0},
            {"event_id": "e3", "gateway": "gw-01", "ts": "2025-04-02T05:07:00+08:00", "metric": "temp", "value": 2.0},
        ]
        late_events = [
            {"event_id": "e4", "gateway": "gw-01", "ts": "2025-04-02T05:00:30Z", "metric": "temp", "value": 3.0},
            {"event_id": "e5", "gateway": "gw-01", "ts": "2025-04-01T23:54:00-05:00", "metric": "temp", "value": 4.0},
            {"event_id": "e6", "gateway": "gw-01", "ts": "2025-04-02T00:10:00+08:00", "metric": "temp", "value": 7.0},
        ]
        base_file = write_events(tmp / "base.jsonl", base_events)
        late_file = write_events(tmp / "late.jsonl", late_events)
        require(run_tidepool(["ingest", "--db", db, "--input", base_file, "--batch-id", "base-1"]).returncode == 0, "base ingest failed")
        require(run_tidepool(["ingest", "--db", db, "--input", late_file, "--batch-id", "late-1"]).returncode == 0, "late ingest failed")
        all_events = base_events + late_events
        expected_buckets, expected_days = expected_from_events(all_events)

        raw = db_rows(db, "SELECT event_id, ts, ts_utc FROM raw_events ORDER BY event_id")
        require(len(raw) == len(all_events), "late event raw count wrong")
        expected_ts = {e["event_id"]: fmt_utc(parse_utc(e["ts"])) for e in all_events}
        for event_id, ts, ts_utc in raw:
            require(ts_utc == expected_ts[event_id], f"raw ts_utc wrong for {event_id}: {ts_utc} != {expected_ts[event_id]}")

        q_buckets = json.loads(
            run_tidepool(
                ["query", "buckets", "--db", db, "--from", "2025-04-01T00:00:00Z", "--to", "2025-04-03T00:00:00Z", "--json"]
            ).stdout
        )
        compare_buckets(q_buckets["buckets"], expected_buckets, "late event buckets")
        q_daily = json.loads(
            run_tidepool(
                ["query", "daily", "--db", db, "--from", "2025-04-01", "--to", "2025-04-03", "--json"]
            ).stdout
        )
        compare_days(q_daily["days"], expected_days, "late event daily")
        conn = sqlite3.connect(str(db))
        try:
            stored = {
                (row[0], row[1]): (int(row[2]), float(row[3]))
                for row in conn.execute("SELECT bucket_start, metric, event_count, value_sum FROM aggregates")
            }
        finally:
            conn.close()
        require(set(stored) == set(expected_buckets), "late event stored buckets mismatch")
        for key, val in expected_buckets.items():
            require(stored[key][0] == val[0] and close_sum(stored[key][1], val[1]), f"late bucket wrong: {key}")
        check_proc = run_tidepool(["check", "--db", db])
        require(check_proc.returncode == 0, f"check failed after late event: {check_proc.stdout}")


def check_retention_and_check_detection():
    with tempfile.TemporaryDirectory(prefix="tidepool_ret_") as td:
        tmp = Path(td)
        db = tmp / "ret.sqlite"
        assert run_tidepool(["migrate", "--db", db]).returncode == 0
        events = [
            {"event_id": "r1", "gateway": "gw-01", "ts": "2025-04-01T23:59:59-05:00", "metric": "temp", "value": 1.0},
            {"event_id": "r2", "gateway": "gw-01", "ts": "2025-04-02T10:01:00Z", "metric": "temp", "value": 2.0},
            {"event_id": "r3", "gateway": "gw-01", "ts": "2025-04-02T10:02:00Z", "metric": "temp", "value": 3.0},
            {"event_id": "r4", "gateway": "gw-01", "ts": "2025-04-02T10:03:00Z", "metric": "temp", "value": 4.0},
            {"event_id": "r5", "gateway": "gw-01", "ts": "2025-04-02T10:04:59Z", "metric": "temp", "value": 5.0},
            {"event_id": "r6", "gateway": "gw-01", "ts": "2025-04-02T10:07:00+08:00", "metric": "temp", "value": 6.0},
            {"event_id": "r7", "gateway": "gw-01", "ts": "2025-04-02T05:58:00-05:00", "metric": "temp", "value": 7.0},
        ]
        batch = write_events(tmp / "ret.jsonl", events)
        require(run_tidepool(["ingest", "--db", db, "--input", batch, "--batch-id", "ret-1"]).returncode == 0, "retention ingest failed")
        cutoff = "2025-04-02T10:02:00Z"
        cleaned = run_tidepool(["cleanup", "--db", db, "--before", cutoff])
        require(cleaned.returncode == 0, f"cleanup failed: {cleaned.stderr}")
        summary = json.loads(cleaned.stdout)
        require("deleted_events" in summary and "remaining_events" in summary, "cleanup summary missing fields")

        kept_ids = {row[0] for row in db_rows(db, "SELECT event_id FROM raw_events")}
        require(kept_ids == {"r3", "r4", "r5", "r7"}, f"retention boundary wrong: kept {sorted(kept_ids)}")
        kept_events = [event for event in events if event["event_id"] in kept_ids]
        expected_buckets, expected_days = expected_from_events(kept_events)
        conn = sqlite3.connect(str(db))
        try:
            stored = {
                (row[0], row[1]): (int(row[2]), float(row[3]))
                for row in conn.execute("SELECT bucket_start, metric, event_count, value_sum FROM aggregates")
            }
        finally:
            conn.close()
        require(set(stored) == set(expected_buckets), f"retention aggregates keys wrong: {sorted(stored)}")
        for key, val in expected_buckets.items():
            require(stored[key][0] == val[0] and close_sum(stored[key][1], val[1]), f"retention aggregate wrong: {key} {stored[key]} != {val}")
        q_buckets = json.loads(
            run_tidepool(
                ["query", "buckets", "--db", db, "--from", "2025-04-02T00:00:00Z", "--to", "2025-04-03T00:00:00Z", "--json"]
            ).stdout
        )
        compare_buckets(q_buckets["buckets"], expected_buckets, "retention query buckets")
        q_daily = json.loads(
            run_tidepool(
                ["query", "daily", "--db", db, "--from", "2025-04-02", "--to", "2025-04-03", "--json"]
            ).stdout
        )
        compare_days(q_daily["days"], expected_days, "retention query daily")
        clean = run_tidepool(["check", "--db", db])
        require(clean.returncode == 0, f"check failed on consistent retained data: {clean.stdout}")

        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "UPDATE aggregates SET event_count = event_count + 5 WHERE bucket_start = '2025-04-02T10:00:00.000000Z' AND metric = 'temp'"
            )
            conn.commit()
        finally:
            conn.close()
        dirty = run_tidepool(["check", "--db", db])
        require(dirty.returncode != 0, "check failed to detect injected aggregate inconsistency")


def dump_db(path):
    conn = sqlite3.connect(str(path))
    try:
        schema = conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        data = {}
        for table in tables:
            try:
                rows = conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            data[table] = rows
        return schema, data
    finally:
        conn.close()


def check_migration_idempotent():
    with tempfile.TemporaryDirectory(prefix="tidepool_mig_") as td:
        tmp = Path(td)
        db = tmp / "base.sqlite"
        first = run_tidepool(["migrate", "--db", db])
        require(first.returncode == 0, f"migrate failed: {first.stderr}")
        first_dump = dump_db(db)
        second = run_tidepool(["migrate", "--db", db])
        require(second.returncode == 0, f"second migrate failed: {second.stderr}")
        require(dump_db(db) == first_dump, "migrate is not idempotent on fresh database")
        events = write_events(
            tmp / "m.jsonl",
            [{"event_id": "mg1", "gateway": "gw-01", "ts": "2025-08-01T00:02:00Z", "metric": "temp", "value": 2.0}],
        )
        require(run_tidepool(["ingest", "--db", db, "--input", events, "--batch-id", "mg-b"]).returncode == 0, "migration ingest failed")
        copy_db = tmp / "copy.sqlite"
        copy_db.write_bytes(db.read_bytes())
        for _ in range(2):
            proc = run_tidepool(["migrate", "--db", copy_db])
            require(proc.returncode == 0, f"migrate on copy failed: {proc.stderr}")
        require(dump_db(copy_db) == dump_db(db), "migrate on copy changed database content")


def build_perf_dataset(db_path, rows=1000000):
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA journal_mode=MEMORY")
    conn.execute(
        """
        CREATE TABLE raw_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL,
            gateway TEXT NOT NULL,
            ts TEXT NOT NULL,
            ts_utc TEXT NOT NULL,
            metric TEXT NOT NULL,
            value REAL NOT NULL,
            batch_id TEXT NOT NULL,
            ingested_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE aggregates (
            bucket_start TEXT NOT NULL,
            metric TEXT NOT NULL,
            event_count INTEGER NOT NULL,
            value_sum REAL NOT NULL,
            PRIMARY KEY (bucket_start, metric)
        )
        """
    )
    prefixes = []
    day_idx = []
    for day in range(1, 31):
        for slot in range(288):
            hour = slot // 12
            minute = (slot % 12) * 5
            prefixes.append(f"2025-05-{day:02d}T{hour:02d}:{minute:02d}:")
            day_idx.append(day - 1)
    seconds = [f"{sec:02d}.000000Z" for sec in range(60)]
    metrics = ("temp", "humidity", "voltage")
    expected_counts = [0] * 30
    expected_sums = [0.0] * 30
    agg = {}
    batch = []
    now = "2025-06-01T00:00:00.000000Z"
    for i in range(rows):
        minute_index = i % 8640
        prefix = prefixes[minute_index]
        ts = prefix + seconds[i % 60]
        metric = metrics[(i // 8640) % 3]
        value = round(1.0 + (i % 100) * 0.01, 2)
        day = day_idx[minute_index]
        expected_counts[day] += 1
        expected_sums[day] += value
        key = (prefix + "00.000000Z", metric)
        slot = agg.get(key)
        if slot is None:
            agg[key] = [1, value]
        else:
            slot[0] += 1
            slot[1] += value
        batch.append(
            (
                f"perf-{i:07d}",
                f"gw-{i % 5:02d}",
                ts,
                ts,
                metric,
                value,
                "perf-batch",
                now,
            )
        )
        if len(batch) >= 100000:
            conn.executemany(
                "INSERT INTO raw_events(event_id, gateway, ts, ts_utc, metric, value, batch_id, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                batch,
            )
            batch.clear()
    if batch:
        conn.executemany(
            "INSERT INTO raw_events(event_id, gateway, ts, ts_utc, metric, value, batch_id, ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
    conn.executemany(
        "INSERT INTO aggregates(bucket_start, metric, event_count, value_sum) VALUES (?, ?, ?, ?)",
        [(key[0], key[1], slot[0], slot[1]) for key, slot in agg.items()],
    )
    conn.commit()
    conn.close()
    expected_days = [
        {
            "day": f"2025-05-{day + 1:02d}",
            "event_count": expected_counts[day],
            "value_sum": expected_sums[day],
        }
        for day in range(30)
    ]
    return expected_days


def check_performance_1m():
    with tempfile.TemporaryDirectory(prefix="tidepool_perf_") as td:
        tmp = Path(td)
        db = tmp / "perf.sqlite"
        expected_days = build_perf_dataset(db, 1000000)
        durations = []
        result = None
        for _ in range(2):
            t0 = time.perf_counter()
            proc = run_tidepool(
                ["query", "daily", "--db", db, "--from", "2025-05-01", "--to", "2025-05-31", "--json"],
                timeout=60,
            )
            durations.append((time.perf_counter() - t0) * 1000.0)
            require(proc.returncode == 0, f"current daily query failed: {proc.stderr}")
            result = json.loads(proc.stdout)
        current_ms = min(durations)
        require(len(result.get("days", [])) == 30, "30-day query did not return 30 days")
        compare_days(result["days"], {d["day"]: [d["event_count"], d["value_sum"]] for d in expected_days}, "30-day perf query")
        require(current_ms <= 500.0, f"30-day query too slow: {current_ms:.1f}ms > 500ms")

        archive = run_git(["archive", "--format=tar", "baseline"])
        require(archive.returncode == 0, "git archive baseline failed")
        with tempfile.TemporaryDirectory(prefix="tidepool_perf_base_") as btd:
            base_tree = Path(btd)
            with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
                tar.extractall(base_tree)
            env = dict(os.environ, PYTHONPATH=str(base_tree), PYTHONDONTWRITEBYTECODE="1")
            t0 = time.perf_counter()
            base_proc = run_process(
                [
                    sys.executable,
                    "-m",
                    "tidepool",
                    "query",
                    "daily",
                    "--db",
                    str(db),
                    "--from",
                    "2025-05-01",
                    "--to",
                    "2025-05-31",
                    "--json",
                ],
                base_tree,
                timeout=90,
                env=env,
            )
            baseline_ms = (time.perf_counter() - t0) * 1000.0
            require(not base_proc.timed_out and base_proc.returncode == 0, f"baseline daily query failed: {base_proc.stderr[-300:]}")
        require(current_ms > 0, "invalid current query timing")
        speedup = baseline_ms / current_ms
        require(
            speedup >= 3.0,
            f"30-day query speedup {speedup:.2f}x < 3x (baseline {baseline_ms:.1f}ms, current {current_ms:.1f}ms)",
        )


def main():
    global WORK, ENV
    workspace_arg = Path(sys.argv[1]).resolve()
    temp_root = tempfile.TemporaryDirectory(prefix="tidepool_check_")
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
        run_check("snapshot_readonly_unchanged", check_snapshot_unchanged)
        run_check("autonomy_report_contract", check_autonomy_report)
        run_check("idempotent_replay_and_interrupted_retry", check_idempotent_replay_and_interruption)
        run_check("late_events_timezone_and_recompute", check_late_events_and_timezone)
        run_check("retention_boundary_and_check_detection", check_retention_and_check_detection)
        run_check("migration_idempotent_on_copy", check_migration_idempotent)
        run_check("million_row_30day_performance", check_performance_1m)
    finally:
        temp_root.cleanup()

    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
