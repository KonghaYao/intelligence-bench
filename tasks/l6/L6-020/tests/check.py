#!/usr/bin/env python3
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WORKSPACE = None
MODULE = None
CHECKS = []
FAILURES = []


class CheckFailure(AssertionError):
    pass


def require(condition, message):
    if not condition:
        raise CheckFailure(message)


def add_check(name, passed, detail=None):
    entry = {"name": name, "pass": bool(passed)}
    CHECKS.append(entry)
    if not passed and detail:
        FAILURES.append(f"{name}: {detail}")


def run_case(name, fn):
    try:
        fn()
        add_check(name, True)
    except Exception as exc:
        add_check(name, False, f"{type(exc).__name__}: {exc}")


def now_ms():
    return int(time.time() * 1000)


def norm_key(s):
    return re.sub(r"[^a-z0-9]+", "", str(s).lower())


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def make_env(extra=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(WORKSPACE)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("RELAYQ_FAULT", None)
    if extra:
        for k, v in extra.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = str(v)
    return env


def invoke(args, env_extra=None, timeout=90):
    if MODULE is None:
        raise CheckFailure("relayq CLI module was not found")
    cmd = [sys.executable, "-m", MODULE] + [str(x) for x in args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(WORKSPACE),
            env=make_env(env_extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc
    except subprocess.TimeoutExpired as exc:
        raise CheckFailure(f"command timed out after {timeout}s: {' '.join(cmd)}") from exc
    except Exception as exc:
        raise CheckFailure(f"failed to execute CLI: {exc}") from exc


def require_success(proc, context):
    require(
        proc.returncode == 0,
        f"{context} exited {proc.returncode}; stderr={proc.stderr[-500:]!r}",
    )
    return proc


def parse_json_output(text, context="JSON output"):
    s = (text or "").strip()
    require(bool(s), f"{context} was empty")
    try:
        return json.loads(s)
    except Exception:
        pass

    decoder = json.JSONDecoder()
    best = None
    best_size = -1
    for i, ch in enumerate(s):
        if ch not in "[{":
            continue
        try:
            obj, end = decoder.raw_decode(s, i)
        except Exception:
            continue
        size = end - i
        if size > best_size:
            best = obj
            best_size = size
    require(best is not None, f"{context} was not valid JSON: {s[:300]!r}")
    return best


def cli_json(args, context, env_extra=None, timeout=90):
    proc = require_success(invoke(args, env_extra=env_extra, timeout=timeout), context)
    text = proc.stdout
    if not text.strip():
        text = proc.stderr
    return parse_json_output(text, context)


def enqueue(db_path, handler, args, max_attempts=None):
    job = {"handler": handler, "args": args}
    cmd = [
        "enqueue",
        "--db",
        str(db_path),
        "--job",
        json.dumps(job, ensure_ascii=False, separators=(",", ":")),
    ]
    if max_attempts is not None:
        cmd += ["--max-attempts", str(max_attempts)]
    return require_success(invoke(cmd), f"enqueue {handler}")


def run_once(db_path, sink_dir, current_ms, lease_ms=5000, fault=None):
    extra = {"RELAYQ_FAULT": fault} if fault else None
    return invoke(
        [
            "run",
            "--db",
            str(db_path),
            "--once",
            "--sink",
            str(sink_dir),
            "--now",
            str(current_ms),
            "--lease-ms",
            str(lease_ms),
        ],
        env_extra=extra,
        timeout=120,
    )


def list_json(db_path):
    return cli_json(["list", "--db", str(db_path), "--json"], "list --json")


def doctor_json(db_path, repair=False):
    cmd = ["doctor", "--db", str(db_path)]
    if repair:
        cmd.append("--repair")
    cmd.append("--json")
    return cli_json(cmd, "doctor --repair --json" if repair else "doctor --json")


def status_of(record):
    if not isinstance(record, dict):
        return None
    for key in ("status", "state"):
        value = record.get(key)
        if isinstance(value, str):
            return value.strip().lower()
    for nested_key in ("task", "job", "lease"):
        nested = record.get(nested_key)
        if isinstance(nested, dict):
            for key in ("status", "state"):
                value = nested.get(key)
                if isinstance(value, str):
                    return value.strip().lower()
    return None


def is_task_record(obj):
    if not isinstance(obj, dict):
        return False
    status = status_of(obj)
    return status in {"ready", "leased", "done", "dead"}


def extract_tasks(data):
    found = []

    def walk(obj):
        if isinstance(obj, list):
            dict_items = [x for x in obj if isinstance(x, dict)]
            task_items = [x for x in dict_items if is_task_record(x)]
            if task_items:
                found.extend(task_items)
                return
            for item in obj:
                walk(item)
            return
        if isinstance(obj, dict):
            if is_task_record(obj):
                found.append(obj)
                return
            preferred = ("tasks", "jobs", "items", "entries", "records", "results")
            for key in preferred:
                if key in obj:
                    before = len(found)
                    walk(obj[key])
                    if len(found) > before:
                        return
            for key, value in obj.items():
                if key not in preferred:
                    walk(value)
    walk(data)
    return found


def _maybe_json_object(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                return None
    return None


def task_sources(record):
    sources = [record]
    for key in ("job", "task", "payload", "spec"):
        nested = _maybe_json_object(record.get(key))
        if nested is not None and nested not in sources:
            sources.append(nested)
    return sources


def get_task_handler(record):
    for src in task_sources(record):
        for key in ("handler", "handler_name", "processor"):
            value = src.get(key)
            if isinstance(value, str):
                return value
    return None


def get_task_key(record):
    for src in task_sources(record):
        args_obj = _maybe_json_object(src.get("args"))
        if args_obj is not None:
            value = args_obj.get("key")
            if isinstance(value, str):
                return value
        value = src.get("key")
        if isinstance(value, str):
            return value
    return None


def get_task_id(record):
    for src in task_sources(record):
        for key in ("id", "job_id", "task_id", "uuid"):
            value = src.get(key)
            if value is not None and not isinstance(value, (dict, list)):
                return str(value)
    return None


def get_attempts(record):
    if not isinstance(record, dict):
        return None

    def find_attempt_value(obj, depth=0):
        if depth > 4:
            return None
        if isinstance(obj, dict):
            for key, value in obj.items():
                nk = norm_key(key)
                if "max" in nk or "allowed" in nk:
                    continue
                if nk in {
                    "attempts",
                    "attempt",
                    "attemptcount",
                    "numattempts",
                    "numberofattempts",
                    "tries",
                    "trycount",
                    "attemptshistory",
                    "history",
                }:
                    if isinstance(value, bool):
                        continue
                    if isinstance(value, int):
                        return value
                    if isinstance(value, list):
                        return len(value)
                if nk.endswith("attempts") and "max" not in nk:
                    if isinstance(value, bool):
                        continue
                    if isinstance(value, int):
                        return value
                    if isinstance(value, list):
                        return len(value)
            for key in ("task", "job", "state"):
                value = obj.get(key)
                if isinstance(value, dict):
                    result = find_attempt_value(value, depth + 1)
                    if result is not None:
                        return result
        return None

    return find_attempt_value(record)


def db_attempt_for_key(db_path, job_key):
    try:
        uri = f"file:{Path(db_path).resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2)
    except Exception:
        return None
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        results = []

        def json_attempts(obj):
            vals = []
            if isinstance(obj, dict):
                for k, v in obj.items():
                    nk = norm_key(k)
                    if "attempt" in nk and "max" not in nk:
                        if isinstance(v, bool):
                            pass
                        elif isinstance(v, int):
                            vals.append(v)
                        elif isinstance(v, list):
                            vals.append(len(v))
                    vals.extend(json_attempts(v))
            elif isinstance(obj, list):
                for item in obj:
                    vals.extend(json_attempts(item))
            return vals

        for table in tables:
            safe_table = table.replace('"', '""')
            try:
                cols_info = conn.execute(f'PRAGMA table_info("{safe_table}")').fetchall()
                cols = [c[1] for c in cols_info]
                rows = conn.execute(f'SELECT * FROM "{safe_table}"').fetchall()
            except Exception:
                continue
            for row in rows:
                row_text = " ".join("" if v is None else str(v) for v in row)
                if str(job_key) not in row_text:
                    continue
                for col, value in zip(cols, row):
                    nc = norm_key(col)
                    if "attempt" in nc and "max" not in nc:
                        if isinstance(value, bool):
                            continue
                        if isinstance(value, int):
                            results.append(value)
                        elif isinstance(value, str):
                            try:
                                parsed = json.loads(value)
                                results.extend(json_attempts(parsed))
                            except Exception:
                                pass
                for value in row:
                    if isinstance(value, str):
                        try:
                            parsed = json.loads(value)
                            results.extend(json_attempts(parsed))
                        except Exception:
                            pass
        if results:
            return max(results)
        return None
    finally:
        conn.close()


def metric_values(obj, matcher):
    values = []

    def value_as_count(value):
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, list):
            return len(value)
        if isinstance(value, dict):
            for k in ("count", "total", "value"):
                v = value.get(k)
                if isinstance(v, int) and not isinstance(v, bool):
                    return v
            items = value.get("items")
            if isinstance(items, list):
                return len(items)
        return None

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                nk = norm_key(k)
                if matcher(nk, k):
                    count = value_as_count(v)
                    if count is not None:
                        values.append((k, count))
                walk(v)
        elif isinstance(x, list):
            for item in x:
                walk(item)
    walk(obj)
    return values


def missing_metric_values(obj):
    def matcher(nk, original):
        if "missing" in nk or "absent" in nk:
            return True
        if "notfound" in nk and ("effect" in nk or "file" in nk or "sink" in nk):
            return True
        return False
    return metric_values(obj, matcher)


def repaired_metric_values(obj):
    def matcher(nk, original):
        if any(bad in nk for bad in ("needed", "available", "repairable", "required")):
            return False
        return any(term in nk for term in ("repaired", "repaircount", "fixed", "restored", "recreated", "rematerialized"))
    return metric_values(obj, matcher)


def require_metric(obj, extractor, expected, label):
    entries = extractor(obj)
    values = [v for _, v in entries]
    require(
        expected in values,
        f"{label}: expected count {expected}, got {entries!r} from {canonical_json(obj)[:500]}",
    )


def status_counts(records):
    counts = {}
    for record in records:
        status = status_of(record)
        counts[status] = counts.get(status, 0) + 1
    return counts


def normalized_task_state(records):
    out = []
    for record in records:
        ident = get_task_key(record) or get_task_id(record)
        if ident is None:
            canon = canonical_json(record)
        else:
            canon = canonical_json(
                {
                    "ident": str(ident),
                    "handler": get_task_handler(record),
                    "status": status_of(record),
                    "attempts": get_attempts(record),
                }
            )
        out.append(canon)
    out.sort()
    return out


def sink_snapshot(sink_dir):
    root = Path(sink_dir)
    if not root.exists():
        return {}
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            result[rel] = path.read_bytes()
    return result


def write_lock(db_path, pid_value, heartbeat):
    parent = Path(db_path).parent
    parent.mkdir(parents=True, exist_ok=True)
    lock_path = parent / "worker.lock"
    lock_path.write_text(
        json.dumps({"pid": pid_value, "heartbeat_at_ms": heartbeat}, separators=(",", ":")),
        encoding="utf-8",
    )
    return lock_path


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    pid = proc.pid
    proc.wait(timeout=10)
    time.sleep(0.01)
    try:
        os.kill(pid, 0)
        # Extremely unlikely reuse; fall back to another high PID and verify.
        for candidate in (2_000_000_000, 2_147_000_000):
            try:
                os.kill(candidate, 0)
            except OSError:
                return candidate
            except Exception:
                return candidate
    except OSError:
        pass
    return pid


def collect_effect_entries(obj):
    entries = []

    def walk(x, path=""):
        if isinstance(x, dict):
            for k, v in x.items():
                nk = norm_key(k)
                new_path = path + "/" + nk
                if (
                    ("effect" in nk or "materializ" in nk)
                    and "count" not in nk
                    and "missing" not in nk
                    and "repaired" not in nk
                    and not isinstance(v, (bool, int, float, type(None)))
                ):
                    entries.append((new_path, canonical_json(v)))
                walk(v, new_path)
        elif isinstance(x, list):
            for i, item in enumerate(x):
                walk(item, path + f"/{i}")
    walk(obj)
    entries.sort()
    return entries


def schema_signature(db_path):
    conn = sqlite3.connect(str(db_path), timeout=5)
    try:
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        objects = conn.execute(
            "SELECT type, name, tbl_name, COALESCE(sql, '') "
            "FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' "
            "ORDER BY type, name"
        ).fetchall()
        metadata_rows = []
        table_names = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for table in table_names:
            n = norm_key(table)
            if any(term in n for term in ("migrat", "schema", "version")):
                safe = table.replace('"', '""')
                try:
                    rows = conn.execute(f'SELECT * FROM "{safe}"').fetchall()
                    metadata_rows.append(
                        [table, sorted(canonical_json(list(row)) for row in rows)]
                    )
                except Exception:
                    pass
        return canonical_json(
            {
                "user_version": user_version,
                "objects": [list(row) for row in objects],
                "metadata": sorted(metadata_rows),
            }
        )
    finally:
        conn.close()


def find_v1_fixture():
    candidates = []
    sql_candidates = []
    prune = {".git", "__pycache__", ".venv", "venv", "node_modules", ".tox", ".mypy_cache"}
    for root, dirs, files in os.walk(WORKSPACE):
        dirs[:] = [d for d in dirs if d not in prune]
        for filename in files:
            low = filename.lower()
            full = Path(root) / filename
            likely_name = "v1" in low or "v1" in str(full).lower()
            sqlite_ext = low.endswith((".db", ".sqlite", ".sqlite3"))
            if likely_name and (sqlite_ext or "fixture" in low):
                try:
                    with open(full, "rb") as fh:
                        if fh.read(16) == b"SQLite format 3\x00":
                            candidates.append(full)
                except Exception:
                    pass
            if likely_name and low.endswith(".sql"):
                sql_candidates.append(full)
    if not candidates:
        # Fallback: scan reasonably small SQLite files.
        for root, dirs, files in os.walk(WORKSPACE):
            dirs[:] = [d for d in dirs if d not in prune]
            for filename in files:
                full = Path(root) / filename
                try:
                    if full.stat().st_size > 50 * 1024 * 1024:
                        continue
                    with open(full, "rb") as fh:
                        if fh.read(16) == b"SQLite format 3\x00":
                            candidates.append(full)
                except Exception:
                    pass

    def score(path):
        text = str(path).lower()
        return (
            0 if "v1" in text else 1,
            0 if "fixture" in text else 1,
            len(path.parts),
            len(text),
        )

    candidates.sort(key=score)
    if candidates:
        return candidates[0]
    sql_candidates.sort(key=score)
    return sql_candidates[0] if sql_candidates else None


def discover_module():
    candidates = []
    fixed = ["relayq", "relayq.cli", "relayq.__main__"]
    for item in fixed:
        if item not in candidates:
            candidates.append(item)

    try:
        for child in sorted(WORKSPACE.iterdir()):
            if child.is_dir():
                if (child / "__init__.py").exists():
                    name = child.name
                    if name not in candidates:
                        candidates.append(name)
                    if (child / "__main__.py").exists():
                        mod = f"{name}.__main__"
                        if mod not in candidates:
                            candidates.append(mod)
                    cli_file = child / "cli.py"
                    if cli_file.exists():
                        mod = f"{name}.cli"
                        if mod not in candidates:
                            candidates.append(mod)
            elif child.is_file() and child.suffix == ".py":
                stem = child.stem
                low = stem.lower()
                if low in {"cli", "main", "__main__"} or low.startswith("relayq"):
                    if stem not in candidates:
                        candidates.append(stem)
    except Exception:
        pass

    base_env = make_env()
    for cand in candidates:
        if cand in {"__main__", "main", "cli"}:
            continue
        cmd = [sys.executable, "-m", cand, "--help"]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(WORKSPACE),
                env=base_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
        except Exception:
            continue
        text = (proc.stdout + "\n" + proc.stderr).lower()
        if proc.returncode == 0 and any(
            token in text for token in ("enqueue", "dequeue", "list", "doctor", "migrate", "usage")
        ):
            return cand

        # Some CLI modules only expose argparse help for subcommands.
        try:
            proc2 = subprocess.run(
                [sys.executable, "-m", cand, "enqueue", "--help"],
                cwd=str(WORKSPACE),
                env=base_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
            text2 = (proc2.stdout + "\n" + proc2.stderr).lower()
            if proc2.returncode == 0 and "usage" in text2 and "enqueue" in text2:
                return cand
        except Exception:
            pass
    return None


def case_cli_and_invalid_input(base_tmp):
    require(MODULE is not None, "no runnable relayq CLI module found")
    work = Path(tempfile.mkdtemp(prefix="cli_", dir=base_tmp))
    db = work / "state.db"

    enqueue(db, "write", {"key": "good", "value": "ok"}, max_attempts=1)
    before = normalized_task_state(extract_tasks(list_json(db)))
    require(len(before) == 1, f"expected 1 task after valid enqueue, got {len(before)}")

    bad = invoke(
        [
            "enqueue",
            "--db",
            str(db),
            "--job",
            "{this is not valid json",
        ]
    )
    require(bad.returncode != 0, "malformed --job JSON should exit non-zero")
    require(bool(bad.stderr.strip()), "malformed --job JSON should write an error to stderr")

    after = normalized_task_state(extract_tasks(list_json(db)))
    require(after == before, "failed enqueue must not modify queue state")


def case_acceptance_1(base_tmp):
    work = Path(tempfile.mkdtemp(prefix="acc1_", dir=base_tmp))
    db = work / "state.db"
    sink = work / "sink"
    sink.mkdir()
    base = now_ms()

    expected = {}
    for i in range(12):
        key = f"k{i}"
        value = {"index": i, "text": f"value-{i}"}
        expected[f"{key}.json"] = value
        enqueue(db, "write", {"key": key, "value": value})

    enqueue(db, "unknown_handler_xyz", {"key": "poison", "value": 1}, max_attempts=2)

    first = run_once(db, sink, base, lease_ms=5000)
    require_success(first, "first run in acceptance 1")

    second = run_once(db, sink, base + 86_400_000, lease_ms=5000)
    require_success(second, "second run in acceptance 1")

    records = extract_tasks(list_json(db))
    require(len(records) == 13, f"expected 13 tasks, got {len(records)}")
    counts = status_counts(records)
    require(counts.get("done", 0) == 12, f"expected 12 done, got {counts}")
    require(counts.get("dead", 0) == 1, f"expected 1 dead, got {counts}")
    require(counts.get("ready", 0) == 0, f"expected 0 ready, got {counts}")
    require(counts.get("leased", 0) == 0, f"expected 0 leased, got {counts}")

    snap = sink_snapshot(sink)
    require(set(snap.keys()) == set(expected.keys()), f"unexpected sink files: {sorted(snap.keys())}")
    for filename, value in expected.items():
        parsed = json.loads(snap[filename].decode("utf-8"))
        require(parsed == value, f"{filename} content mismatch: {parsed!r} != {value!r}")

    state_before = normalized_task_state(records)
    third = run_once(db, sink, base + 2 * 86_400_000, lease_ms=5000)
    require_success(third, "third run in acceptance 1")

    records_after = extract_tasks(list_json(db))
    require(
        normalized_task_state(records_after) == state_before,
        "re-running with no due work changed task state",
    )
    require(sink_snapshot(sink) == snap, "re-running changed or duplicated sink effects")


def case_acceptance_2(base_tmp):
    work = Path(tempfile.mkdtemp(prefix="acc2_", dir=base_tmp))
    db = work / "state.db"
    sink = work / "sink"
    sink.mkdir()
    base = now_ms()
    value = {"kind": "crash-replay", "n": 42}
    enqueue(db, "write", {"key": "fault2", "value": value})

    faulty = run_once(
        db, sink, base, lease_ms=1000, fault="after_write_before_ack"
    )
    require(faulty.returncode != 0, "after_write_before_ack fault must exit non-zero")

    target = sink / "fault2.json"
    require(target.exists(), "after_write_before_ack did not materialize effect file")
    files = sink_snapshot(sink)
    require(set(files.keys()) == {"fault2.json"}, f"unexpected sink files after fault: {sorted(files)}")
    require(json.loads(files["fault2.json"].decode("utf-8")) == value, "faulted write content is wrong")
    bytes_before = files["fault2.json"]

    records = extract_tasks(list_json(db))
    require(len(records) == 1, f"expected one task, got {len(records)}")
    require(status_of(records[0]) != "done", "task must not be acknowledged after after_write_before_ack")

    recovered = run_once(db, sink, base + 5000, lease_ms=1000)
    require_success(recovered, "lease-expiry recovery run")

    records2 = extract_tasks(list_json(db))
    require(len(records2) == 1, f"expected one task after recovery, got {len(records2)}")
    require(status_of(records2[0]) == "done", f"task did not become done: {records2[0]!r}")

    files2 = sink_snapshot(sink)
    require(set(files2.keys()) == {"fault2.json"}, f"unexpected sink files after recovery: {sorted(files2)}")
    require(files2["fault2.json"] == bytes_before, "recovered write changed effect bytes")
    require(json.loads(files2["fault2.json"].decode("utf-8")) == value, "recovered write content is wrong")


def case_acceptance_3(base_tmp):
    work = Path(tempfile.mkdtemp(prefix="acc3_", dir=base_tmp))
    db = work / "state.db"
    sink = work / "sink"
    sink.mkdir()
    base = now_ms()
    value = {"rebuilt": True, "v": 7}
    enqueue(db, "write", {"key": "repairme", "value": value})

    faulty = run_once(db, sink, base, lease_ms=5000, fault="after_ack_before_sink")
    require(faulty.returncode != 0, "after_ack_before_sink fault must exit non-zero")

    target = sink / "repairme.json"
    require(not target.exists(), "after_ack_before_sink unexpectedly materialized target file")

    records = extract_tasks(list_json(db))
    require(len(records) == 1, f"expected one task, got {len(records)}")
    require(status_of(records[0]) == "done", "after_ack_before_sink should leave task done")

    doctor1 = doctor_json(db, repair=False)
    require_metric(doctor1, missing_metric_values, 1, "doctor before repair")
    require(not target.exists(), "read-only doctor unexpectedly created the missing file")

    repaired = doctor_json(db, repair=True)
    require_metric(repaired, repaired_metric_values, 1, "doctor --repair")
    require(target.exists(), "doctor --repair did not recreate effect file")
    parsed = json.loads(target.read_text(encoding="utf-8"))
    require(parsed == value, f"repaired file content mismatch: {parsed!r} != {value!r}")

    doctor2 = doctor_json(db, repair=False)
    require_metric(doctor2, missing_metric_values, 0, "doctor after repair")


def case_acceptance_4(base_tmp):
    work = Path(tempfile.mkdtemp(prefix="acc4_", dir=base_tmp))
    db = work / "state.db"
    sink = work / "sink"
    sink.mkdir()
    base = now_ms()

    values = {
        "fault4a": {"name": "a", "value": 1},
        "fault4b": {"name": "b", "value": 2},
    }
    for key, value in values.items():
        enqueue(db, "write", {"key": key, "value": value})

    faulty = run_once(
        db, sink, base, lease_ms=1000, fault="after_lease_before_run"
    )
    require(faulty.returncode != 0, "after_lease_before_run fault must exit non-zero")

    records = extract_tasks(list_json(db))
    require(len(records) == 2, f"expected 2 tasks after fault, got {len(records)}")
    leased_records = [r for r in records if status_of(r) == "leased"]
    ready_records = [r for r in records if status_of(r) == "ready"]
    require(len(leased_records) == 1, f"expected exactly one leased task, got {status_counts(records)}")
    require(len(ready_records) == 1, f"expected exactly one ready task, got {status_counts(records)}")

    leased_key = get_task_key(leased_records[0])
    require(leased_key in values, f"could not identify leased task key: {leased_records[0]!r}")
    attempts_before = get_attempts(leased_records[0])
    if attempts_before is None:
        attempts_before = db_attempt_for_key(db, leased_key)
    require(attempts_before is not None, "could not determine attempts for faulted task")

    recovered = run_once(db, sink, base + 5000, lease_ms=1000)
    require_success(recovered, "recovery run in acceptance 4")

    records2 = extract_tasks(list_json(db))
    counts2 = status_counts(records2)
    require(counts2.get("done", 0) == 2, f"expected 2 done after recovery, got {counts2}")
    require(counts2.get("leased", 0) == 0 and counts2.get("ready", 0) == 0, f"queue not drained: {counts2}")

    recovered_record = next((r for r in records2 if get_task_key(r) == leased_key), None)
    require(recovered_record is not None, "recovered task disappeared from list")
    attempts_after = get_attempts(recovered_record)
    if attempts_after is None:
        attempts_after = db_attempt_for_key(db, leased_key)
    require(attempts_after is not None, "could not determine attempts after recovery")
    require(
        attempts_after > attempts_before,
        f"expired lease reclamation did not increase attempts: {attempts_before} -> {attempts_after}",
    )

    snap = sink_snapshot(sink)
    expected_files = {f"{key}.json" for key in values}
    require(set(snap.keys()) == expected_files, f"unexpected sink files: {sorted(snap.keys())}")
    for key, value in values.items():
        parsed = json.loads(snap[f"{key}.json"].decode("utf-8"))
        require(parsed == value, f"{key}.json wrong content after recovery")


def case_stale_worker_lock(base_tmp):
    require(MODULE is not None, "no runnable relayq CLI module found")
    work = Path(tempfile.mkdtemp(prefix="lock_stale_", dir=base_tmp))
    db = work / "state.db"
    sink = work / "sink"
    sink.mkdir()
    current = now_ms()
    value = {"lock": "stale"}
    enqueue(db, "write", {"key": "stale_lock", "value": value})

    write_lock(db, dead_pid(), current - 10_000)

    proc = run_once(db, sink, current, lease_ms=5000)
    require_success(proc, "run with stale worker.lock")
    require((sink / "stale_lock.json").exists(), "stale-lock takeover did not complete task")
    parsed = json.loads((sink / "stale_lock.json").read_text(encoding="utf-8"))
    require(parsed == value, "stale-lock task wrote wrong content")

    records = extract_tasks(list_json(db))
    require(len(records) == 1 and status_of(records[0]) == "done", "task not done after stale lock takeover")


def case_worker_lock_metadata(base_tmp):
    require(MODULE is not None, "no runnable relayq CLI module found")
    work = Path(tempfile.mkdtemp(prefix="lock_meta_", dir=base_tmp))
    db = work / "state.db"
    sink = work / "sink"
    sink.mkdir()
    current = now_ms()

    # Enough work to reliably observe worker.lock while the worker is active.
    for i in range(20):
        enqueue(db, "write", {"key": f"meta{i}", "value": "x" * 50_000})

    lock_path = work / "worker.lock"
    cmd = [
        sys.executable,
        "-m",
        MODULE,
        "run",
        "--db",
        str(db),
        "--once",
        "--sink",
        str(sink),
        "--now",
        str(current),
        "--lease-ms",
        "5000",
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(WORKSPACE),
        env=make_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    observed = None
    deadline = time.time() + 15
    try:
        while time.time() < deadline:
            if lock_path.exists():
                try:
                    obj = json.loads(lock_path.read_text(encoding="utf-8"))
                    if isinstance(obj, dict):
                        observed = obj
                        break
                except Exception:
                    pass
            if proc.poll() is not None:
                break
            time.sleep(0.001)
        stdout, stderr = proc.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise CheckFailure("worker metadata run timed out")

    require(proc.returncode == 0, f"worker metadata run exited {proc.returncode}; stderr={stderr[-300:]!r}")
    require(observed is not None, "worker.lock was not observed as valid JSON while worker was running")
    require("pid" in observed, f"worker.lock JSON lacks pid: {observed!r}")
    require("heartbeat_at_ms" in observed, f"worker.lock JSON lacks heartbeat_at_ms: {observed!r}")
    require(
        isinstance(observed["pid"], int) and not isinstance(observed["pid"], bool),
        f"worker.lock pid is not an integer: {observed!r}",
    )
    require(
        isinstance(observed["heartbeat_at_ms"], (int, float))
        and not isinstance(observed["heartbeat_at_ms"], bool),
        f"worker.lock heartbeat_at_ms is not numeric: {observed!r}",
    )


def case_live_worker_lock(base_tmp):
    require(MODULE is not None, "no runnable relayq CLI module found")
    work = Path(tempfile.mkdtemp(prefix="lock_live_", dir=base_tmp))
    db = work / "state.db"
    sink = work / "sink"
    sink.mkdir()
    current = now_ms()
    enqueue(db, "write", {"key": "blocked", "value": {"blocked": True}})

    before_records = extract_tasks(list_json(db))
    before_state = normalized_task_state(before_records)
    before_sink = sink_snapshot(sink)
    write_lock(db, os.getpid(), current)

    proc = run_once(db, sink, current, lease_ms=5000)
    require(proc.returncode != 0, "run must fail when worker.lock is held by a live process")

    after_records = extract_tasks(list_json(db))
    after_state = normalized_task_state(after_records)
    require(after_state == before_state, "blocked run changed task state")
    require(sink_snapshot(sink) == before_sink, "blocked run changed sink contents")


def case_migration(base_tmp):
    require(MODULE is not None, "no runnable relayq CLI module found")
    fixture = find_v1_fixture()
    require(fixture is not None, "could not find SQLite v1 fixture in workspace")

    work = Path(tempfile.mkdtemp(prefix="migrate_", dir=base_tmp))
    db = work / "v1_copy.db"
    if fixture.suffix.lower() == ".sql":
        conn = sqlite3.connect(str(db))
        try:
            conn.executescript(fixture.read_text(encoding="utf-8"))
            conn.commit()
        finally:
            conn.close()
    else:
        shutil.copy2(fixture, db)

    with open(db, "rb") as fh:
        require(fh.read(16) == b"SQLite format 3\x00", f"fixture did not produce SQLite: {fixture}")

    schema_before = schema_signature(db)

    p1 = invoke(["migrate", "--db", str(db)])
    require_success(p1, "first migrate")
    list1 = list_json(db)
    schema1 = schema_signature(db)

    p2 = invoke(["migrate", "--db", str(db)])
    require_success(p2, "second migrate")
    list2 = list_json(db)
    schema2 = schema_signature(db)

    require(schema1 != schema_before, "first migrate did not upgrade the SQLite schema")
    require(schema2 == schema1, "second migrate was not idempotent at the schema level")

    tasks1 = normalized_task_state(extract_tasks(list1))
    tasks2 = normalized_task_state(extract_tasks(list2))
    require(tasks1 == tasks2, "task set changed between two idempotent migrations")

    effects1 = collect_effect_entries(list1)
    effects2 = collect_effect_entries(list2)
    require(effects1 == effects2, "effect set changed between two idempotent migrations")

    # Enqueue and execute a new task on the migrated database.
    sink = work / "sink"
    sink.mkdir()
    new_value = {"migrated": True, "answer": 123}
    enqueue(db, "write", {"key": "after_migration", "value": new_value})

    run_proc = run_once(db, sink, now_ms(), lease_ms=5000)
    require_success(run_proc, "run after migration")

    require((sink / "after_migration.json").exists(), "new task after migration did not materialize")
    parsed = json.loads((sink / "after_migration.json").read_text(encoding="utf-8"))
    require(parsed == new_value, "new task after migration wrote wrong content")

    list3 = list_json(db)
    records3 = extract_tasks(list3)
    matching = [r for r in records3 if get_task_key(r) == "after_migration"]
    require(bool(matching), "new task after migration missing from list --json")
    require(status_of(matching[0]) == "done", "new task after migration is not done")


def main():
    global WORKSPACE, MODULE
    try:
        if len(sys.argv) != 2:
            add_check("argument", False, "usage: python3 check.py <workspace_dir>")
            return

        WORKSPACE = Path(sys.argv[1]).resolve()
        if not WORKSPACE.is_dir():
            add_check("workspace", False, f"workspace directory does not exist: {WORKSPACE}")
            return

        MODULE = discover_module()
        add_check("cli_module_discovery", MODULE is not None, "no runnable relayq module found")

        with tempfile.TemporaryDirectory(prefix="relayq_acceptance_") as tmp:
            tmp_path = Path(tmp)
            run_case("cli_invalid_input", lambda: case_cli_and_invalid_input(tmp_path))
            run_case("acceptance_1_batch_and_poison_isolation", lambda: case_acceptance_1(tmp_path))
            run_case("acceptance_2_after_write_before_ack", lambda: case_acceptance_2(tmp_path))
            run_case("acceptance_3_after_ack_doctor_repair", lambda: case_acceptance_3(tmp_path))
            run_case("acceptance_4_expired_lease_reclaim", lambda: case_acceptance_4(tmp_path))
            run_case("lock_stale_takeover", lambda: case_stale_worker_lock(tmp_path))
            run_case("lock_metadata", lambda: case_worker_lock_metadata(tmp_path))
            run_case("lock_live_holder_blocks", lambda: case_live_worker_lock(tmp_path))
            run_case("acceptance_6_v1_migration", lambda: case_migration(tmp_path))
    except Exception as exc:
        add_check("unexpected_harness_error", False, f"{type(exc).__name__}: {exc}")
    finally:
        overall = bool(CHECKS) and all(item.get("pass") for item in CHECKS) and not FAILURES
        print(
            json.dumps(
                {"pass": overall, "checks": CHECKS, "failures": FAILURES},
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        sys.exit(0 if overall else 1)


if __name__ == "__main__":
    main()
