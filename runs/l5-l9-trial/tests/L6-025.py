import copy
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import traceback
import urllib.parse
from pathlib import Path

CHECKS = []
FAILURES = []


def record(name, ok, detail=""):
    ok = bool(ok)
    CHECKS.append({"name": name, "pass": ok})
    if not ok:
        FAILURES.append(f"{name}: {detail}" if detail else name)
    return ok


def safe_record(name, fn):
    try:
        ok, detail = fn()
        return record(name, ok, detail)
    except Exception as exc:
        return record(name, False, f"{type(exc).__name__}: {exc}")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(65536)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def is_sqlite_file(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except Exception:
        return False


def run_cmd(cmd, cwd, env, timeout=60):
    try:
        p = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        return {
            "rc": p.returncode,
            "stdout": p.stdout or "",
            "stderr": p.stderr or "",
            "timeout": False,
        }
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return {
            "rc": None,
            "stdout": out,
            "stderr": err + "\nTIMEOUT",
            "timeout": True,
        }
    except Exception as exc:
        return {
            "rc": None,
            "stdout": "",
            "stderr": f"SPAWN_ERROR: {type(exc).__name__}: {exc}",
            "timeout": False,
        }


def run_flowforge(args, workspace, env, timeout=60):
    return run_cmd(
        [sys.executable, "-m", "flowforge"] + list(args),
        workspace,
        env,
        timeout=timeout,
    )


def find_files(root, predicate, max_depth=8):
    root = Path(root)
    found = []
    if not root.exists():
        return found

    def walk(p, depth):
        if depth > max_depth:
            return
        try:
            entries = list(p.iterdir())
        except Exception:
            return
        for e in entries:
            if e.name in {".git", "__pycache__", ".venv", "venv", ".mypy_cache"}:
                continue
            try:
                if e.is_dir():
                    walk(e, depth + 1)
                elif e.is_file() and predicate(e):
                    found.append(e)
            except Exception:
                pass

    walk(root, 0)
    return found


def find_named(root, names):
    wanted = {n.lower() for n in names}
    return find_files(root, lambda p: p.name.lower() in wanted, max_depth=8)


def find_first_artifact(root, names):
    files = find_named(root, names)
    if not files:
        return None

    def score(p):
        try:
            rel = p.relative_to(root)
            depth = len(rel.parts)
        except Exception:
            depth = 99
        return (depth, str(p).lower())

    files.sort(key=score)
    return files[0]


def find_all_sqlite(root):
    return [
        p
        for p in find_files(
            root,
            lambda p: p.suffix.lower() in {".sqlite", ".sqlite3", ".db", ".bak"}
            or p.name.lower().endswith(".sqlite")
            or is_sqlite_file(p),
            max_depth=8,
        )
        if is_sqlite_file(p)
    ]


def sqlite_ro(path):
    uri = "file:" + urllib.parse.quote(str(Path(path).resolve())) + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=5)


def sqlite_tables(path):
    con = sqlite_ro(path)
    try:
        rows = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        return {str(r[0]).lower(): str(r[0]) for r in rows}
    finally:
        con.close()


def table_columns(path, table):
    con = sqlite_ro(path)
    try:
        rows = con.execute(f'PRAGMA table_info("{table}")').fetchall()
        return [str(r[1]).lower() for r in rows]
    finally:
        con.close()


def table_count(path, table):
    con = sqlite_ro(path)
    try:
        return con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    finally:
        con.close()


def query_scalar(path, sql, params=()):
    con = sqlite_ro(path)
    try:
        row = con.execute(sql, params).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def find_v2_db(files):
    required = {"jobs", "partitions", "leases", "attempts", "sink_receipts", "rebalance_log"}
    best = None
    best_score = -1
    for p in files:
        try:
            tabs = sqlite_tables(p)
        except Exception:
            continue
        score = len(required.intersection(set(tabs.keys())))
        if score > best_score:
            best_score = score
            best = p
    return best, best_score


def get_table_actual(path, wanted):
    tabs = sqlite_tables(path)
    return tabs.get(wanted.lower())


def read_job_rows(path):
    con = sqlite_ro(path)
    rows = []
    try:
        tab = get_table_actual(path, "jobs")
        if not tab:
            return rows
        cols = table_columns(path, tab)
        order_col = None
        for c in ("order_id", "orderid", "job_id", "external_id", "id"):
            if c in cols:
                order_col = c
                break
        status_col = None
        for c in ("status", "state"):
            if c in cols:
                status_col = c
                break
        tenant_col = None
        for c in ("tenant_id", "tenant"):
            if c in cols:
                tenant_col = c
                break
        select_cols = []
        idx = {}
        for i, col in enumerate([order_col, status_col, tenant_col]):
            if col:
                idx[col] = i
                select_cols.append(col)
        if not select_cols:
            return rows
        quoted = ",".join(f'"{c}"' for c in select_cols)
        raw = con.execute(f'SELECT {quoted} FROM "{tab}"').fetchall()
        for r in raw:
            d = {}
            for col, pos in idx.items():
                d[col] = r[pos]
            oid = d.get(order_col) if order_col else None
            st = d.get(status_col) if status_col else None
            te = d.get(tenant_col) if tenant_col else None
            rows.append({"order_id": None if oid is None else str(oid), "status": st, "tenant": te})
        return rows
    finally:
        con.close()


def schema_version_seen(path):
    versions = []
    try:
        con = sqlite_ro(path)
        try:
            uv = con.execute("PRAGMA user_version").fetchone()
            if uv and isinstance(uv[0], int):
                versions.append(uv[0])
        finally:
            con.close()
    except Exception:
        pass
    try:
        tabs = sqlite_tables(path)
        for low, actual in tabs.items():
            if any(k in low for k in ("schema_version", "schemaversion", "meta", "metadata")):
                con = sqlite_ro(path)
                try:
                    cols = table_columns(path, actual)
                    for col in cols:
                        if "version" in col or col in ("value", "v"):
                            try:
                                rows = con.execute(
                                    f'SELECT "{col}" FROM "{actual}"'
                                ).fetchall()
                                for r in rows:
                                    v = r[0]
                                    if isinstance(v, (int, float)):
                                        versions.append(int(v))
                                    elif isinstance(v, str):
                                        m = re.search(r"\d+", v)
                                        if m:
                                            versions.append(int(m.group(0)))
                            except Exception:
                                pass
                finally:
                    con.close()
    except Exception:
        pass
    return versions


def json_or_embedded(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    for start in ("{", "["):
        idx = text.find(start)
        if idx >= 0:
            try:
                return json.loads(text[idx:])
            except Exception:
                pass
    return None


def read_summary_file(path):
    if not path or not Path(path).exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def summary_sink_ids(summary):
    if not isinstance(summary, dict):
        return None
    v = summary.get("sink_ids")
    if isinstance(v, list):
        return [str(x) for x in v]
    if isinstance(v, dict):
        return [str(x) for x in v.keys()]
    if isinstance(v, (tuple, set)):
        return [str(x) for x in v]
    return None


def parse_sink_log(path):
    ids = []
    raw_success = []
    if not path or not Path(path).exists():
        return ids, raw_success
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ids, raw_success

    for line in lines:
        s = line.strip()
        if not s:
            continue
        obj = None
        try:
            obj = json.loads(s)
        except Exception:
            obj = None

        if isinstance(obj, dict):
            status = str(
                obj.get("status", obj.get("outcome", obj.get("result", "")))
            ).lower()
            if status in {"failed", "failure", "error", "rejected", "cancelled"}:
                continue
            oid = None
            for k in ("order_id", "orderId", "job_id", "jobId", "external_id", "id"):
                if k in obj and obj[k] is not None:
                    oid = str(obj[k])
                    break
            if oid is None:
                # find nested order_id
                def find_oid(x):
                    if isinstance(x, dict):
                        for kk, vv in x.items():
                            if kk in ("order_id", "orderId", "job_id", "jobId"):
                                return str(vv)
                        for vv in x.values():
                            z = find_oid(vv)
                            if z is not None:
                                return z
                    elif isinstance(x, list):
                        for vv in x:
                            z = find_oid(vv)
                            if z is not None:
                                return z
                    return None

                oid = find_oid(obj)
            if oid is not None:
                ids.append(oid)
                raw_success.append(s)
                continue
        elif isinstance(obj, str):
            if obj.strip():
                ids.append(obj.strip())
                raw_success.append(s)
                continue

        m = re.search(
            r'(?:order_id|orderId|job_id|order)\s*["\']?\s*[:=]\s*["\']?([A-Za-z0-9_.:-]+)',
            s,
        )
        if m:
            ids.append(m.group(1))
            raw_success.append(s)
        elif " " not in s and len(s) < 200:
            ids.append(s)
            raw_success.append(s)

    return ids, raw_success


def read_metrics(path):
    metrics = []
    bad = 0
    if not path or not Path(path).exists():
        return metrics, bad
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                metrics.append(json.loads(s))
            except Exception:
                bad += 1
    except Exception:
        pass
    return metrics, bad


def flatten_tree(obj, prefix="", out=None):
    if out is None:
        out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k)
            full = f"{prefix}.{key}" if prefix else key
            out.append((full.lower(), v))
            flatten_tree(v, full, out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            flatten_tree(v, f"{prefix}[{i}]", out)
    return out


def all_artifact_text(root):
    parts = []
    if not root or not Path(root).exists():
        return ""
    for p in find_files(
        root,
        lambda x: x.suffix.lower()
        in {".json", ".jsonl", ".log", ".txt", ".md", ".sqlite", ".db"}
        or x.name.lower() in {"sink.log"},
        max_depth=7,
    ):
        try:
            if p.stat().st_size <= 3_000_000:
                parts.append(p.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            pass
    for p in find_all_sqlite(root):
        try:
            tabs = sqlite_tables(p)
            con = sqlite_ro(p)
            try:
                for _, actual in list(tabs.items())[:30]:
                    try:
                        rows = con.execute(f'SELECT * FROM "{actual}" LIMIT 200').fetchall()
                        for row in rows:
                            parts.append(" ".join(str(x) for x in row if x is not None))
                    except Exception:
                        pass
            finally:
                con.close()
        except Exception:
            pass
    return "\n".join(parts)


def string_contains_any(text, needles):
    low = (text or "").lower()
    return any(n.lower() in low for n in needles)


def recursive_key_values(obj, out=None):
    if out is None:
        out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.append((str(k), v))
            recursive_key_values(v, out)
    elif isinstance(obj, list):
        for v in obj:
            recursive_key_values(v, out)
    return out


def numeric_values_for_key_fragments(obj, fragments):
    vals = []
    for k, v in recursive_key_values(obj):
        lk = k.lower()
        if all(frag.lower() in lk for frag in fragments):
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                vals.append(float(v))
            elif isinstance(v, list):
                for x in v:
                    if isinstance(x, (int, float)) and not isinstance(x, bool):
                        vals.append(float(x))
    return vals


def count_rebalances(summary):
    if not isinstance(summary, dict) or "rebalance_events" not in summary:
        return None
    v = summary["rebalance_events"]
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, list):
        return len(v)
    if isinstance(v, dict):
        for k in ("count", "total", "events"):
            if k in v and isinstance(v[k], (int, float)):
                return int(v[k])
        return len(v)
    return None


def terminal_counts_equal(a, b):
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    norm = lambda d: {str(k): int(v) for k, v in d.items() if isinstance(v, (int, float))}
    return norm(a) == norm(b)


def terminal_done_count(summary):
    if not isinstance(summary, dict):
        return 0
    tc = summary.get("terminal_counts")
    if not isinstance(tc, dict):
        return 0
    total = 0
    for k, v in tc.items():
        lk = str(k).lower()
        if lk in {"done", "completed", "complete", "succeeded", "success"}:
            if isinstance(v, (int, float)):
                total += int(v)
    return total


def count_statuses(rows):
    out = {}
    for r in rows:
        s = str(r.get("status") or "unknown").lower()
        out[s] = out.get(s, 0) + 1
    return out


def extract_partition_load_snapshots(history):
    snapshots = []
    if isinstance(history, list):
        for item in history:
            snap = None
            if isinstance(item, dict):
                for key in (
                    "loads",
                    "partition_loads",
                    "backlogs",
                    "partitions",
                    "load",
                    "backlog",
                    "values",
                ):
                    val = item.get(key)
                    if isinstance(val, dict):
                        nums = [float(v) for v in val.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
                        if nums:
                            snap = nums
                            break
                    elif isinstance(val, list):
                        nums = []
                        for x in val:
                            if isinstance(x, (int, float)) and not isinstance(x, bool):
                                nums.append(float(x))
                            elif isinstance(x, dict):
                                for kk in ("load", "backlog", "count"):
                                    if isinstance(x.get(kk), (int, float)):
                                        nums.append(float(x[kk]))
                                        break
                        if nums:
                            snap = nums
                            break
                if snap is None:
                    numeric_vals = []
                    for k, v in item.items():
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            lk = str(k).lower()
                            if any(t in lk for t in ("load", "backlog", "count", "value")):
                                numeric_vals.append(float(v))
                    if numeric_vals:
                        snap = numeric_vals
                if snap is None and item and all(
                    re.match(r"^-?\d+$", str(k)) for k in item.keys()
                ):
                    nums = [float(v) for v in item.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
                    if nums:
                        snap = nums
            elif isinstance(item, list):
                nums = [float(v) for v in item if isinstance(v, (int, float)) and not isinstance(v, bool)]
                if nums:
                    snap = nums
            if snap:
                snapshots.append(snap)
    elif isinstance(history, dict):
        # maybe mapping timestamp -> loads
        for _, v in history.items():
            sub = extract_partition_load_snapshots([v])
            snapshots.extend(sub)
    return snapshots


def partition_ratio_active(nums, min_total=0):
    vals = [x for x in nums if x > 0]
    if len(vals) < 2:
        return None
    if min_total and sum(vals) < min_total:
        return None
    med = statistics.median(vals)
    if med <= 0:
        return None
    return max(vals) / med


class ScenarioFactory:
    def __init__(self, workspace):
        self.workspace = Path(workspace)
        self.scenarios = []
        self.base = {}
        self._discover()

    def _discover(self):
        candidates = find_files(
            self.workspace,
            lambda p: p.suffix.lower() == ".json" and p.stat().st_size <= 2_000_000,
            max_depth=7,
        )
        for p in candidates:
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(obj, dict):
                    self.scenarios.append((p, obj))
            except Exception:
                pass

        if not self.scenarios:
            self.base = {
                "name": "baseline",
                "seed": 12345,
                "jobs": [],
            }
            return

        def score(item):
            p, s = item
            low = (p.name + " " + json.dumps(s, ensure_ascii=False)[:2000]).lower()
            val = 0
            if "jobs" in s and isinstance(s.get("jobs"), list):
                val += 8
            if "faults" in s:
                fv = s.get("faults")
                if isinstance(fv, list) and len(fv) == 0:
                    val += 2
                else:
                    val -= 4
            if "tenants" in s:
                val += 2
            if "partitions" in s or "partition_count" in s:
                val += 2
            if any(k in low for k in ("baseline", "stable", "normal", "basic")):
                val += 4
            if any(k in low for k in ("crash", "sigkill", "skew", "slow", "burst", "rebalance")):
                val -= 5
            if "seed" in s:
                val += 1
            return val

        self.scenarios.sort(key=score, reverse=True)
        self.base = copy.deepcopy(self.scenarios[0][1])

    def find_template(self, predicate):
        for _, sc in self.scenarios:
            stack = [sc]
            while stack:
                x = stack.pop()
                if isinstance(x, dict):
                    strs = " ".join(
                        str(v) for v in x.values() if isinstance(v, (str, int, float))
                    ).lower()
                    keys = " ".join(str(k) for k in x.keys()).lower()
                    if predicate(x, strs, keys):
                        return copy.deepcopy(x)
                    stack.extend(x.values())
                elif isinstance(x, list):
                    stack.extend(x)
        return None

    @staticmethod
    def _make_job(template, oid, tenant, priority, arrival_ms, partition=None):
        job = copy.deepcopy(template) if isinstance(template, dict) else {}
        job.update(
            {
                "order_id": oid,
                "job_id": oid,
                "tenant_id": tenant,
                "tenant": tenant,
                "priority": priority,
                "enqueue_at_ms": arrival_ms,
                "arrival_ms": arrival_ms,
                "submit_ms": arrival_ms,
                "created_at_ms": arrival_ms,
                "ready_at_ms": arrival_ms,
                "payload": {"tenant_id": tenant, "priority": priority},
            }
        )
        if partition is not None:
            job["partition_id"] = partition
            job["partition"] = partition
        if "id" in job:
            job["id"] = oid
        return job

    def make_scenario(self, name, job_specs, cfg=None, faults=None, extra_root=None):
        cfg = cfg or {}
        sc = copy.deepcopy(self.base) if isinstance(self.base, dict) else {}
        sc["name"] = name
        sc["seed"] = int(cfg.get("seed", 12345))

        # Clear inherited special event lists.
        for k in (
            "faults",
            "fault_plan",
            "kill_events",
            "injections",
            "phases",
            "quota_changes",
            "tenant_quota_schedule",
            "load_changes",
        ):
            if k in sc:
                sc[k] = []
        if isinstance(sc.get("config"), dict):
            for k in ("faults", "phases", "quota_changes"):
                if k in sc["config"]:
                    sc["config"][k] = []

        # Find a job template from existing job list.
        template = None
        job_lists = []

        def collect_job_lists(obj, path=""):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    lk = str(k).lower()
                    if isinstance(v, list) and lk in {
                        "jobs",
                        "orders",
                        "job_specs",
                        "requests",
                        "workload_jobs",
                        "items",
                    }:
                        if not v or any(isinstance(z, dict) for z in v[:3]):
                            job_lists.append((obj, k))
                    if isinstance(v, (dict, list)) and path.count(".") < 4:
                        collect_job_lists(v, path + "." + str(k))
            elif isinstance(obj, list):
                for i, v in enumerate(obj[:10]):
                    if isinstance(v, (dict, list)):
                        collect_job_lists(v, path + f"[{i}]")

        collect_job_lists(sc)
        for lst, key in job_lists:
            if lst[key]:
                for z in lst[key]:
                    if isinstance(z, dict):
                        template = z
                        break
                if template is not None:
                    break

        jobs = []
        for i, spec in enumerate(job_specs):
            if isinstance(spec, dict):
                tenant = str(spec.get("tenant", spec.get("tenant_id", "t0")))
                priority = int(spec.get("priority", 50))
                arrival_ms = int(spec.get("arrival_ms", 0))
                partition = spec.get("partition", spec.get("partition_id"))
                oid = str(spec.get("order_id", f"ff-{name}-{i:04d}"))
                jobs.append(
                    self._make_job(template, oid, tenant, priority, arrival_ms, partition)
                )
            else:
                jobs.append(
                    self._make_job(template, f"ff-{name}-{i:04d}", "t0", 50, i * 10, None)
                )

        if job_lists:
            for lst, key in job_lists:
                if key in ("jobs", "orders", "job_specs", "workload_jobs"):
                    lst[key] = copy.deepcopy(jobs)
        sc["jobs"] = copy.deepcopy(jobs)

        for k in ("job_count", "num_jobs", "total_jobs", "total_orders"):
            sc[k] = len(jobs)

        # Core config, with aliases at root and in common containers.
        aliases = {
            "duration_ms": cfg.get("duration_ms", 3000),
            "run_ms": cfg.get("duration_ms", 3000),
            "max_duration_ms": cfg.get("duration_ms", 3000),
            "duration_s": cfg.get("duration_ms", 3000) / 1000.0,
            "duration_seconds": cfg.get("duration_ms", 3000) / 1000.0,
            "metrics_interval_ms": cfg.get("metrics_interval_ms", 100),
            "telemetry_interval_ms": cfg.get("metrics_interval_ms", 100),
            "lease_ms": cfg.get("lease_ms", 400),
            "lease_timeout_ms": cfg.get("lease_ms", 400),
            "lease_duration_ms": cfg.get("lease_ms", 400),
            "workers": cfg.get("workers", 4),
            "worker_count": cfg.get("workers", 4),
            "max_workers": cfg.get("workers", 4),
            "partition_count": cfg.get("partitions", 4),
            "initial_partitions": cfg.get("partitions", 4),
            "window_ms": cfg.get("window_ms", 300),
            "rolling_window_ms": cfg.get("window_ms", 300),
            "sustained_windows": cfg.get("sustained_windows", 3),
            "cooldown_ms": cfg.get("cooldown_ms", 800),
            "rebalance_cooldown_ms": cfg.get("cooldown_ms", 800),
            "max_rebalances": cfg.get("max_rebalances", 4),
            "rebalance_max_moves": cfg.get("max_rebalances", 4),
            "skew_threshold": cfg.get("skew_threshold", 2.0),
            "overload_ratio": cfg.get("skew_threshold", 2.0),
            "rebalance_threshold": cfg.get("skew_threshold", 2.0),
            "priority_aging_ms": cfg.get("aging_ms", 700),
            "aging_ms": cfg.get("aging_ms", 700),
            "max_wait_ms": cfg.get("aging_ms", 700),
            "max_in_memory_ready": cfg.get("max_in_memory_ready", 10000),
            "memory_budget": cfg.get("max_in_memory_ready", 10000),
            "ready_buffer_limit": cfg.get("max_in_memory_ready", 10000),
            "default_delay_ms": cfg.get("default_delay_ms", 10),
            "service_delay_ms": cfg.get("default_delay_ms", 10),
            "simulated_delay_ms": cfg.get("default_delay_ms", 10),
            "tenant_p99_threshold_ms": cfg.get("tenant_p99_threshold_ms", 500),
            "max_tenant_wait_budget_ms": cfg.get("max_wait_budget_ms", 1500),
            "max_wait_budget_ms": cfg.get("max_wait_budget_ms", 1500),
            "quota_restore_ms": cfg.get("quota_restore_ms", 0),
            "recovery_attempts": 3,
        }
        for k, v in aliases.items():
            sc[k] = v
        if "partitions" in sc:
            if isinstance(sc["partitions"], (int, float)):
                sc["partitions"] = cfg.get("partitions", 4)
        else:
            sc["partitions"] = cfg.get("partitions", 4)

        for container in ("config", "runtime", "scheduler", "limits", "rebalance"):
            if not isinstance(sc.get(container), dict):
                sc[container] = {}
        sc["config"].update(aliases)
        sc["runtime"].update(
            {
                "metrics_interval_ms": aliases["metrics_interval_ms"],
                "lease_ms": aliases["lease_ms"],
                "workers": aliases["workers"],
            }
        )
        sc["scheduler"].update(
            {
                "aging_ms": aliases["aging_ms"],
                "max_wait_ms": aliases["max_wait_ms"],
                "partition_count": aliases["partition_count"],
                "max_in_memory_ready": aliases["max_in_memory_ready"],
            }
        )
        sc["limits"].update(
            {
                "max_in_memory_ready": aliases["max_in_memory_ready"],
                "memory_budget": aliases["memory_budget"],
            }
        )
        sc["rebalance"].update(
            {
                "cooldown_ms": aliases["cooldown_ms"],
                "sustained_windows": aliases["sustained_windows"],
                "skew_threshold": aliases["skew_threshold"],
                "max_rebalances": aliases["max_rebalances"],
            }
        )

        if "metrics_interval_ms" not in sc:
            sc["metrics_interval_ms"] = aliases["metrics_interval_ms"]

        if faults is not None:
            for k in ("faults", "fault_plan", "injections"):
                sc[k] = copy.deepcopy(faults)

        if extra_root:
            for k, v in extra_root.items():
                sc[k] = copy.deepcopy(v)

        return sc

    def apply_tenant_profiles(self, sc, profiles, quotas=None):
        profiles = profiles or {}
        quotas = quotas or {}
        if not isinstance(sc.get("tenants"), dict):
            sc["tenants"] = copy.deepcopy(profiles)
        else:
            vals = list(sc["tenants"].values())
            if not vals or isinstance(vals[0], dict):
                for t, p in profiles.items():
                    cur = sc["tenants"].get(t)
                    if not isinstance(cur, dict):
                        cur = {}
                    cur = copy.deepcopy(cur)
                    cur.update(copy.deepcopy(p))
                    sc["tenants"][t] = cur
            else:
                # Preserve candidate's original shape and provide alternate maps.
                pass

        for cname in ("tenant_profiles", "tenant_configs", "tenant_settings"):
            if not isinstance(sc.get(cname), dict):
                sc[cname] = {}
            sc[cname].update(copy.deepcopy(profiles))
        sc["tenant_quotas"] = copy.deepcopy(quotas)
        sc["tenant_delays_ms"] = {
            t: int(p.get("latency_ms", p.get("delay_ms", 0)))
            for t, p in profiles.items()
        }
        sc["slow_tenants"] = {
            t: int(p.get("latency_ms", p.get("delay_ms", 0)))
            for t, p in profiles.items()
            if int(p.get("latency_ms", p.get("delay_ms", 0))) >= 100
        }
        if not isinstance(sc.get("simulator"), dict):
            sc["simulator"] = {}
        sc["simulator"]["tenant_delays_ms"] = copy.deepcopy(sc["tenant_delays_ms"])
        sc["simulator"]["default_delay_ms"] = int(
            sc.get("default_delay_ms", 10)
        )

    def crash_fault(self, phase, order_id):
        tmpl = self.find_template(
            lambda d, s, k: (
                any(x in s for x in ("sigkill", "kill", "crash"))
                or "phase" in k
            )
            and any(kk in d for kk in ("type", "kind", "action", "phase", "point"))
        )
        f = copy.deepcopy(tmpl) if isinstance(tmpl, dict) else {}
        old_type = str(f.get("type", f.get("kind", "")))
        if not any(x in old_type.lower() for x in ("sigkill", "kill", "crash")):
            f["type"] = "sigkill"
        f["signal"] = "SIGKILL"
        f["phase"] = phase
        f["point"] = phase
        f["stage"] = phase
        f["when"] = phase
        f["order_id"] = order_id
        f["job_id"] = order_id
        f["worker_id"] = "A"
        f["worker"] = "A"
        f["delay_ms"] = 0
        f["once"] = True
        return f

    def stale_fault(self, order_id, delay_ms):
        tmpl = self.find_template(
            lambda d, s, k: any(x in s for x in ("stale", "fencing", "old_epoch", "epoch_reject"))
        )
        f = copy.deepcopy(tmpl) if isinstance(tmpl, dict) else {}
        f["type"] = f.get("type", "stale_epoch_write")
        f["kind"] = f.get("kind", "stale_worker_resume")
        f["action"] = f.get("action", "resume_stale_worker")
        f["event"] = f.get("event", "stale_epoch_write")
        f["worker"] = "A"
        f["worker_id"] = "A"
        f["owner"] = "A"
        f["order_id"] = order_id
        f["job_id"] = order_id
        f["delay_ms"] = delay_ms
        f["after_ms"] = delay_ms
        f["resume_after_lease"] = True
        f["epoch"] = 1
        return f


def run_replay(scenario, workspace, env, tmpdir, filename, workdir, timeout=60):
    scenario_path = Path(tmpdir) / filename
    scenario_path.write_text(
        json.dumps(scenario, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    res = run_flowforge(
        ["replay", "--scenario", str(scenario_path), "--workdir", str(workdir)],
        workspace,
        env,
        timeout=timeout,
    )
    return res, scenario_path


def gather_replay_artifacts(workdir):
    summary_path = find_first_artifact(workdir, ["summary.json"])
    sink_path = find_first_artifact(workdir, ["sink.log"])
    metrics_path = find_first_artifact(workdir, ["metrics.jsonl"])
    summary = read_summary_file(summary_path)
    sink_ids, sink_lines = parse_sink_log(sink_path)
    metrics, bad_metrics = read_metrics(metrics_path)
    dbs = find_all_sqlite(workdir)
    db, db_score = find_v2_db(dbs)
    return {
        "summary_path": summary_path,
        "summary": summary,
        "sink_path": sink_path,
        "sink_ids": sink_ids,
        "sink_lines": sink_lines,
        "metrics_path": metrics_path,
        "metrics": metrics,
        "bad_metrics": bad_metrics,
        "db": db,
        "db_score": db_score,
        "dbs": dbs,
    }


def duplicate_values(vals):
    seen = set()
    dup = set()
    for v in vals:
        if v in seen:
            dup.add(v)
        seen.add(v)
    return dup


def check_required_summary(summary):
    missing = []
    required = [
        "jobs_total",
        "sink_ids",
        "terminal_counts",
        "partition_load_history",
        "rebalance_events",
        "tenant_p99_ms",
        "max_in_memory_ready",
    ]
    if not isinstance(summary, dict):
        return False, "summary.json missing or not a JSON object"
    for k in required:
        if k not in summary:
            missing.append(k)
    if missing:
        return False, "missing required summary fields: " + ",".join(missing)
    if not isinstance(summary.get("sink_ids"), (list, dict)):
        return False, "sink_ids is not a list/dict"
    if not isinstance(summary.get("terminal_counts"), dict):
        return False, "terminal_counts is not an object"
    if not isinstance(summary.get("partition_load_history"), (list, dict)) or len(summary["partition_load_history"]) == 0:
        return False, "partition_load_history is empty or invalid"
    if not isinstance(summary.get("tenant_p99_ms"), dict):
        return False, "tenant_p99_ms is not an object"
    if not isinstance(summary.get("max_in_memory_ready"), (int, float)) or isinstance(summary.get("max_in_memory_ready"), bool):
        return False, "max_in_memory_ready is not numeric"
    return True, ""


def check_metrics_contract(metrics_path, metrics, bad_metrics, require_rebalance_evidence=False):
    if not metrics_path or not Path(metrics_path).exists():
        return False, "metrics.jsonl not found"
    if bad_metrics > max(1, len(metrics) // 10):
        return False, f"metrics.jsonl contains {bad_metrics} invalid JSON lines"
    if len(metrics) < 2:
        return False, f"metrics.jsonl has only {len(metrics)} lines"

    keys = []
    values = []
    for obj in metrics:
        for k, v in flatten_tree(obj):
            keys.append(k)
            values.append(v)
    joined_keys = "\n".join(keys).lower()

    problems = []
    if not any(("backlog" in k or ("partition" in k and "pending" in k)) for k in keys):
        problems.append("partition backlog field")
    if not any(("latency" in k or "p99" in k) for k in keys):
        problems.append("latency field")
    if not any(("fail" in k and ("rate" in k or "ratio" in k)) or k.endswith("failure_rate") for k in keys):
        problems.append("failure rate field")
    if not any(
        ("lease" in k and ("timeout" in k or "expir" in k or "reclaim" in k or "recovered" in k))
        or "lease_timeouts" in k
        for k in keys
    ):
        problems.append("lease timeout field")
    if not any("rebalance" in k for k in keys):
        problems.append("rebalance field")

    if require_rebalance_evidence:
        found_evidence = False
        for obj in metrics:
            for k, v in flatten_tree(obj):
                lk = k.lower()
                if "rebalance" in lk:
                    blob = json.dumps(obj, ensure_ascii=False).lower()
                    if any(w in blob for w in ("evidence", "basis", "reason", "before", "trigger", "load")):
                        found_evidence = True
                        break
            if found_evidence:
                break
        if not found_evidence:
            problems.append("rebalance evidence/before-data in metrics")

    if problems:
        return False, "metrics missing: " + ", ".join(problems)
    return True, ""


def check_v2_database(db_path):
    if not db_path or not Path(db_path).exists():
        return False, "no state database found"
    try:
        tabs = set(sqlite_tables(db_path).keys())
    except Exception as exc:
        return False, f"cannot open state db: {exc}"
    required = {"jobs", "partitions", "leases", "attempts", "sink_receipts", "rebalance_log"}
    missing = sorted(required - tabs)
    if missing:
        return False, "missing v2 tables: " + ",".join(missing)
    versions = schema_version_seen(db_path)
    if not any(v >= 2 for v in versions):
        return False, f"no schema version >= 2 found (versions={versions})"
    rows = read_job_rows(db_path)
    ids = [r["order_id"] for r in rows if r["order_id"] is not None]
    dup = duplicate_values(ids)
    if dup:
        return False, "duplicate order ids in jobs table: " + ",".join(sorted(dup)[:5])
    # sink_receipts should not have duplicate order ids if it exposes one.
    try:
        tab = get_table_actual(db_path, "sink_receipts")
        cols = table_columns(db_path, tab)
        ocol = None
        for c in ("order_id", "orderid", "job_id"):
            if c in cols:
                ocol = c
                break
        if ocol:
            con = sqlite_ro(db_path)
            try:
                vals = [str(r[0]) for r in con.execute(f'SELECT "{ocol}" FROM "{tab}"').fetchall()]
                if duplicate_values(vals):
                    return False, "duplicate sink_receipts entries"
            finally:
                con.close()
    except Exception:
        pass
    return True, ""


def check_sink_matches(summary, sink_ids, expected_ids, require_all=True):
    if summary is None:
        return False, "summary missing"
    if not isinstance(sink_ids, list):
        return False, "sink parser failed"
    dup = duplicate_values(sink_ids)
    if dup:
        return False, "duplicate sink records: " + ",".join(sorted(dup)[:8])
    sids = summary_sink_ids(summary)
    if sids is None:
        return False, "summary.sink_ids invalid"
    if duplicate_values(sids):
        return False, "summary.sink_ids contains duplicates"
    if set(sids) != set(sink_ids):
        return False, "summary.sink_ids differs from raw sink.log"
    if require_all:
        expected = set(expected_ids)
        got = set(sink_ids)
        if got != expected:
            missing = sorted(expected - got)[:8]
            extra = sorted(got - expected)[:8]
            return False, f"sink ids mismatch missing={missing} extra={extra}"
    return True, ""


def check_state_jobs_cover(db_path, expected_ids, require_done=False):
    if not db_path or not Path(db_path).exists():
        return False, "state db missing"
    rows = read_job_rows(db_path)
    ids = [r["order_id"] for r in rows if r["order_id"] is not None]
    dup = duplicate_values(ids)
    if dup:
        return False, "duplicate job ids in state: " + ",".join(sorted(dup)[:5])
    expected = set(expected_ids)
    got = set(ids)
    if not expected.issubset(got):
        return False, "state missing job ids: " + ",".join(sorted(expected - got)[:8])
    if require_done:
        done_ids = {
            r["order_id"]
            for r in rows
            if str(r["status"] or "").lower() in {"done", "completed", "succeeded", "success", "complete"}
        }
        missing_done = sorted(expected - done_ids)
        if missing_done:
            return False, "jobs not done in state: " + ",".join(missing_done[:8])
    return True, ""


def normalize_bytes_for_workdir(path, workdir):
    data = Path(path).read_bytes()
    wd = str(Path(workdir)).encode()
    return data.replace(wd, b"<WORKDIR>")


def create_v1_sqlite(path):
    if Path(path).exists():
        Path(path).unlink()
    con = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA user_version = 1")
        con.execute(
            """
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT UNIQUE NOT NULL,
                status TEXT NOT NULL,
                tenant_id TEXT,
                priority INTEGER DEFAULT 0,
                payload TEXT,
                attempts INTEGER DEFAULT 0,
                created_at REAL DEFAULT 0,
                updated_at REAL DEFAULT 0,
                available_at REAL DEFAULT 0
            )
            """
        )
        con.execute(
            "CREATE TABLE schema_version (id INTEGER PRIMARY KEY, version INTEGER NOT NULL, applied_at REAL)"
        )
        con.execute(
            "INSERT INTO schema_version(id, version, applied_at) VALUES (1, 1, 0)"
        )
        rows = []
        for i in range(12):
            oid = f"v1-order-{i:03d}"
            if i < 6:
                st = "pending"
            elif i < 9:
                st = "running"
            else:
                st = "done"
            tenant = f"t{i % 3}"
            payload = json.dumps({"order_id": oid, "tenant_id": tenant})
            rows.append(
                (
                    oid,
                    st,
                    tenant,
                    10 + i,
                    payload,
                    0,
                    float(i),
                    float(i),
                    float(i),
                )
            )
        con.executemany(
            """
            INSERT INTO jobs(order_id,status,tenant_id,priority,payload,attempts,created_at,updated_at,available_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        con.commit()
    finally:
        con.close()


def get_v1_ids(path):
    con = sqlite_ro(path)
    try:
        return {str(r[0]) for r in con.execute("SELECT order_id FROM jobs").fetchall()}
    finally:
        con.close()


def job_completion_timestamps(db_path, expected_ids):
    out = {}
    if not db_path or not Path(db_path).exists():
        return out
    try:
        con = sqlite_ro(db_path)
        try:
            tab = get_table_actual(db_path, "jobs")
            cols = table_columns(db_path, tab)
            ocol = None
            for c in ("order_id", "job_id", "id"):
                if c in cols:
                    ocol = c
                    break
            tcols = [c for c in cols if any(x in c for x in ("created", "enqueue", "arrival", "submit"))]
            fcols = [c for c in cols if any(x in c for x in ("completed", "finished", "done_at", "updated"))]
            if not ocol or not fcols:
                return out
            ccol = tcols[0] if tcols else None
            fcol = fcols[0]
            sel = [ocol, fcol] + ([ccol] if ccol else [])
            q = ",".join(f'"{c}"' for c in sel)
            for r in con.execute(f'SELECT {q} FROM "{tab}"').fetchall():
                oid = str(r[0])
                if oid not in expected_ids:
                    continue
                finish = r[1]
                start = r[2] if ccol else None
                out[oid] = (start, finish)
        finally:
            con.close()
    except Exception:
        pass
    return out


def parse_time_value(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = float(v)
        if x > 1e12:
            return x / 1000.0
        return x
    if isinstance(v, str):
        try:
            return float(v)
        except Exception:
            return None
    return None


def summary_tenant_metric(summary, tenant, fragments):
    if not isinstance(summary, dict):
        return None
    for k, v in recursive_key_values(summary):
        lk = k.lower()
        if any(f.lower() in lk for f in fragments):
            if isinstance(v, dict):
                if tenant in v and isinstance(v[tenant], (int, float)):
                    return float(v[tenant])
                for kk, vv in v.items():
                    if str(kk) == tenant and isinstance(vv, (int, float)):
                        return float(vv)
            if tenant in lk and isinstance(v, (int, float)):
                return float(v)
    return None


def main():
    if len(sys.argv) != 2:
        record("cli_arguments", False, "usage: python3 check.py <workspace_dir>")
        return 1
    workspace = Path(sys.argv[1]).resolve()
    if not workspace.is_dir():
        record("workspace_exists", False, f"not a directory: {workspace}")
        return 1

    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONHASHSEED"] = "0"

    with tempfile.TemporaryDirectory(prefix="flowforge-accept-") as td:
        tmp = Path(td)

        # 0. importability
        imp = run_cmd(
            [sys.executable, "-c", "import flowforge"],
            workspace,
            env,
            timeout=20,
        )
        record(
            "package_import",
            imp["rc"] == 0,
            f"rc={imp['rc']} stderr={imp['stderr'][:400]}",
        )

        # 1. v1 -> v2 migration, twice, inspect, backup
        mig_dir = tmp / "migration"
        mig_dir.mkdir()
        state_path = mig_dir / "state.sqlite"
        create_v1_sqlite(state_path)
        original_ids = get_v1_ids(state_path)
        original_done = query_scalar(
            state_path, "SELECT COUNT(*) FROM jobs WHERE status='done'"
        )
        original_total = query_scalar(state_path, "SELECT COUNT(*) FROM jobs")
        before_files = set(str(p.relative_to(mig_dir)) for p in find_files(mig_dir, lambda p: True))

        mig1 = run_flowforge(
            ["migrate", "--state", str(state_path), "--to", "2"],
            workspace,
            env,
            timeout=45,
        )
        record(
            "migrate_first_exit_zero",
            mig1["rc"] == 0,
            f"rc={mig1['rc']} stderr={mig1['stderr'][:500]}",
        )

        after_files = find_all_sqlite(mig_dir)
        v2_db, v2_score = find_v2_db(after_files)
        if v2_db is None:
            v2_db = state_path if is_sqlite_file(state_path) else None
            v2_score = 0
        db_ok, db_msg = check_v2_database(v2_db)
        record("migration_v2_schema", db_ok, db_msg)

        # inspect v2
        ins2 = run_flowforge(
            ["inspect", "--state", str(state_path)],
            workspace,
            env,
            timeout=30,
        )
        record(
            "inspect_v2_exit_zero",
            ins2["rc"] == 0 and bool((ins2["stdout"] + ins2["stderr"]).strip()),
            f"rc={ins2['rc']} output={(ins2['stdout'] + ins2['stderr'])[:300]}",
        )

        # second migration
        mig2 = run_flowforge(
            ["migrate", "--state", str(state_path), "--to", "2"],
            workspace,
            env,
            timeout=45,
        )
        record(
            "migrate_second_idempotent_exit_zero",
            mig2["rc"] == 0,
            f"rc={mig2['rc']} stderr={mig2['stderr'][:500]}",
        )

        if v2_db and Path(v2_db).exists():
            rows_after = read_job_rows(v2_db)
            ids_after = [r["order_id"] for r in rows_after if r["order_id"] is not None]
            dup_after = duplicate_values(ids_after)
            total_after = query_scalar(v2_db, 'SELECT COUNT(*) FROM "jobs"')
            done_after = query_scalar(
                v2_db,
                'SELECT COUNT(*) FROM "jobs" WHERE lower(CAST(status AS TEXT)) IN (\'done\',\'completed\',\'succeeded\',\'success\')',
            )
            record(
                "migration_preserves_total_and_ids",
                (not dup_after)
                and total_after == original_total
                and original_ids.issubset(set(ids_after)),
                f"total_before={original_total} total_after={total_after} dup={sorted(dup_after)[:5]}",
            )
            record(
                "migration_preserves_done_count",
                done_after == original_done,
                f"done_before={original_done} done_after={done_after}",
            )
        else:
            record("migration_preserves_total_and_ids", False, "no usable v2 database")
            record("migration_preserves_done_count", False, "no usable v2 database")

        # locate v1 backup
        backup = None
        for p in find_all_sqlite(mig_dir):
            if v2_db and str(p) == str(v2_db):
                continue
            try:
                tabs = sqlite_tables(p)
                if "jobs" in tabs and "partitions" not in tabs:
                    backup = p
                    break
            except Exception:
                pass
        if backup is None:
            # Maybe migration wrote backup to an explicit path mentioned in stdout.
            m = re.search(
                r"([^\s\"']*\.(?:sqlite|db|bak|backup))",
                mig1["stdout"] + "\n" + mig1["stderr"],
                re.IGNORECASE,
            )
            if m:
                cand = Path(m.group(1))
                if not cand.is_absolute():
                    cand = (workspace / cand).resolve()
                if cand.exists() and is_sqlite_file(cand):
                    backup = cand
        record("v1_backup_exists", backup is not None, "no read-only v1 backup database found")

        if backup is not None:
            backup_hash = sha256_file(backup)
            ins1 = run_flowforge(
                ["inspect", "--state", str(backup)],
                workspace,
                env,
                timeout=30,
            )
            backup_hash_after = sha256_file(backup)
            record(
                "inspect_v1_backup_readonly",
                ins1["rc"] == 0
                and bool((ins1["stdout"] + ins1["stderr"]).strip())
                and backup_hash == backup_hash_after,
                f"rc={ins1['rc']} changed={backup_hash != backup_hash_after}",
            )
        else:
            record("inspect_v1_backup_readonly", False, "backup unavailable")

        # migrations / CLI negative cases and no output on failure
        bad_state = mig_dir / "corrupt.sqlite"
        bad_state.write_bytes(b"not a sqlite database\x00\x01")
        bad_hash = sha256_file(bad_state)
        bad_mig = run_flowforge(
            ["migrate", "--state", str(bad_state), "--to", "2"],
            workspace,
            env,
            timeout=20,
        )
        record(
            "migrate_corrupt_state_fails",
            bad_mig["rc"] not in (0, None)
            and bool((bad_mig["stdout"] + bad_mig["stderr"]).strip())
            and sha256_file(bad_state) == bad_hash,
            f"rc={bad_mig['rc']} stderr={bad_mig['stderr'][:300]}",
        )

        missing_mig = run_flowforge(
            ["migrate", "--state", str(mig_dir / "missing.sqlite"), "--to", "2"],
            workspace,
            env,
            timeout=20,
        )
        record(
            "migrate_missing_state_fails",
            missing_mig["rc"] not in (0, None)
            and bool((missing_mig["stdout"] + missing_mig["stderr"]).strip()),
            f"rc={missing_mig['rc']} stderr={missing_mig['stderr'][:300]}",
        )
        missing_ins = run_flowforge(
            ["inspect", "--state", str(mig_dir / "missing2.sqlite")],
            workspace,
            env,
            timeout=20,
        )
        record(
            "inspect_missing_state_fails",
            missing_ins["rc"] not in (0, None)
            and bool((missing_ins["stdout"] + missing_ins["stderr"]).strip()),
            f"rc={missing_ins['rc']} stderr={missing_ins['stderr'][:300]}",
        )

        bad_scenario_dir = tmp / "bad_scenario"
        bad_scenario_dir.mkdir()
        bad_scenario_file = bad_scenario_dir / "bad.json"
        bad_scenario_file.write_text("{not json", encoding="utf-8")
        bad_workdir = tmp / "bad_workdir"
        bad_workdir.mkdir()
        bad_replay = run_flowforge(
            [
                "replay",
                "--scenario",
                str(bad_scenario_file),
                "--workdir",
                str(bad_workdir),
            ],
            workspace,
            env,
            timeout=20,
        )
        outputs_after_bad = find_named(bad_workdir, ["summary.json", "sink.log", "metrics.jsonl"])
        record(
            "replay_invalid_input_fails_without_output",
            bad_replay["rc"] not in (0, None)
            and bool((bad_replay["stdout"] + bad_replay["stderr"]).strip())
            and not outputs_after_bad,
            f"rc={bad_replay['rc']} outputs={[str(p) for p in outputs_after_bad]} stderr={bad_replay['stderr'][:300]}",
        )

        missing_workdir = tmp / "missing_workdir"
        missing_workdir.mkdir()
        miss_sc = tmp / "no-such-scenario.json"
        miss_replay = run_flowforge(
            [
                "replay",
                "--scenario",
                str(miss_sc),
                "--workdir",
                str(missing_workdir),
            ],
            workspace,
            env,
            timeout=20,
        )
        miss_outputs = find_named(missing_workdir, ["summary.json", "sink.log", "metrics.jsonl"])
        record(
            "replay_missing_scenario_fails_without_output",
            miss_replay["rc"] not in (0, None)
            and bool((miss_replay["stdout"] + miss_replay["stderr"]).strip())
            and not miss_outputs,
            f"rc={miss_replay['rc']} outputs={[str(p) for p in miss_outputs]}",
        )

        factory = ScenarioFactory(workspace)

        # Baseline deterministic replay and metrics/summary contract
        baseline_specs = [
            {"tenant": f"t{i%2}", "priority": 50, "arrival_ms": i * 10}
            for i in range(8)
        ]
        baseline_ids = [f"ff-baseline-{i:04d}" for i in range(8)]
        baseline_sc = factory.make_scenario(
            "accept-baseline",
            [dict(s, order_id=baseline_ids[i]) for i, s in enumerate(baseline_specs)],
            cfg={
                "duration_ms": 3000,
                "lease_ms": 300,
                "workers": 4,
                "partitions": 4,
                "metrics_interval_ms": 100,
                "default_delay_ms": 10,
                "max_in_memory_ready": 1000,
            },
            faults=[],
        )
        factory.apply_tenant_profiles(
            baseline_sc,
            {
                "t0": {"latency_ms": 10, "delay_ms": 10, "quota": 100, "max_in_flight": 4},
                "t1": {"latency_ms": 10, "delay_ms": 10, "quota": 100, "max_in_flight": 4},
            },
            quotas={"t0": 100, "t1": 100},
        )

        bdir1 = tmp / "baseline1"
        bdir2 = tmp / "baseline2"
        bres1, bscpath1 = run_replay(
            baseline_sc, workspace, env, tmp, "baseline1.json", bdir1, timeout=45
        )
        bres2, _ = run_replay(
            baseline_sc, workspace, env, tmp, "baseline2.json", bdir2, timeout=45
        )
        art1 = gather_replay_artifacts(bdir1)
        art2 = gather_replay_artifacts(bdir2)
        record(
            "baseline_replay_exit_zero",
            bres1["rc"] == 0,
            f"rc={bres1['rc']} stderr={bres1['stderr'][:500]}",
        )

        sum_ok, sum_msg = check_required_summary(art1["summary"])
        record("summary_required_fields", sum_ok, sum_msg)

        sink_ok, sink_msg = check_sink_matches(
            art1["summary"], art1["sink_ids"], baseline_ids, require_all=True
        )
        record("baseline_sink_exactly_once", sink_ok, sink_msg)

        total_ok = (
            isinstance(art1["summary"], dict)
            and art1["summary"].get("jobs_total") == len(baseline_ids)
        )
        record(
            "summary_jobs_total",
            total_ok,
            f"jobs_total={art1['summary'].get('jobs_total') if isinstance(art1['summary'], dict) else None} expected={len(baseline_ids)}",
        )
        done_ok = terminal_done_count(art1["summary"]) == len(baseline_ids)
        record(
            "baseline_terminal_done",
            done_ok,
            f"done_count={terminal_done_count(art1['summary'])} expected={len(baseline_ids)}",
        )

        metrics_ok, metrics_msg = check_metrics_contract(
            art1["metrics_path"], art1["metrics"], art1["bad_metrics"], False
        )
        record("metrics_required_semantics", metrics_ok, metrics_msg)

        replay_db_ok, replay_db_msg = check_v2_database(art1["db"])
        record("replay_state_v2_schema", replay_db_ok, replay_db_msg)
        state_ok, state_msg = check_state_jobs_cover(
            art1["db"], baseline_ids, require_done=True
        )
        record("replay_state_terminal_jobs", state_ok, state_msg)

        # byte-level determinism
        if (
            art1["summary_path"]
            and art2["summary_path"]
            and art1["sink_path"]
            and art2["sink_path"]
        ):
            norm1 = normalize_bytes_for_workdir(art1["summary_path"], bdir1)
            norm2 = normalize_bytes_for_workdir(art2["summary_path"], bdir2)
            record(
                "replay_summary_deterministic_bytes",
                norm1 == norm2,
                "summary.json bytes differ between identical runs",
            )
            s1 = art1["sink_path"].read_bytes()
            s2 = art2["sink_path"].read_bytes()
            record(
                "replay_sink_deterministic_bytes",
                s1 == s2,
                "sink.log bytes differ between identical runs",
            )
        else:
            record("replay_summary_deterministic_bytes", False, "missing summary in one run")
            record("replay_sink_deterministic_bytes", False, "missing sink in one run")

        # 2. SIGKILL at three commit boundaries and recovery to convergence
        crash_specs = [
            {
                "order_id": f"ff-crash-{i:04d}",
                "tenant": f"tc{i%2}",
                "priority": 50,
                "arrival_ms": i * 20,
            }
            for i in range(4)
        ]
        crash_ids = [s["order_id"] for s in crash_specs]

        def crash_scenario(phase=None, target=None):
            faults = []
            if phase is not None:
                faults = [factory.crash_fault(phase, target)]
            sc = factory.make_scenario(
                "accept-crash-" + (phase or "control"),
                crash_specs,
                cfg={
                    "duration_ms": 3500,
                    "lease_ms": 250,
                    "workers": 3,
                    "partitions": 4,
                    "metrics_interval_ms": 100,
                    "default_delay_ms": 8,
                    "max_in_memory_ready": 100,
                },
                faults=faults,
            )
            factory.apply_tenant_profiles(
                sc,
                {
                    "tc0": {"latency_ms": 8, "delay_ms": 8, "quota": 50},
                    "tc1": {"latency_ms": 8, "delay_ms": 8, "quota": 50},
                },
                quotas={"tc0": 50, "tc1": 50},
            )
            return sc

        control_dir = tmp / "crash_control"
        ctrl_sc = crash_scenario(None, None)
        ctrl_res, _ = run_replay(
            ctrl_sc, workspace, env, tmp, "crash-control.json", control_dir, timeout=45
        )
        ctrl_art = gather_replay_artifacts(control_dir)
        ctrl_ok = (
            ctrl_res["rc"] == 0
            and ctrl_art["summary"] is not None
            and set(ctrl_art["sink_ids"]) == set(crash_ids)
            and not duplicate_values(ctrl_art["sink_ids"])
        )
        record("crash_control_converged", ctrl_ok, f"rc={ctrl_res['rc']} sink={ctrl_art['sink_ids']}")

        phases = [
            "before_sink",
            "after_sink_before_ack",
            "after_ack_before_commit",
        ]
        for pi, phase in enumerate(phases):
            wd = tmp / f"crash_{pi}"
            fsc = crash_scenario(phase, crash_ids[0])
            first, _ = run_replay(
                fsc, workspace, env, tmp, f"crash-{pi}-fault.json", wd, timeout=40
            )
            first_art = gather_replay_artifacts(wd)
            first_text = all_artifact_text(wd)
            fired = (
                first["rc"] not in (0, None)
                or first_art["summary"] is None
                or set(first_art["sink_ids"]) != set(crash_ids)
                or string_contains_any(
                    first_text, ["sigkill", "kill", "crash", phase]
                )
            )

            # Recovery runs without reinjecting the kill.
            rec_sc = crash_scenario(None, None)
            converged = False
            final_res = first
            for attempt in range(3):
                art_now = gather_replay_artifacts(wd)
                if (
                    art_now["summary"] is not None
                    and set(art_now["sink_ids"]) == set(crash_ids)
                    and not duplicate_values(art_now["sink_ids"])
                ):
                    converged = True
                    break
                final_res, _ = run_replay(
                    rec_sc,
                    workspace,
                    env,
                    tmp,
                    f"crash-{pi}-recover-{attempt}.json",
                    wd,
                    timeout=40,
                )
            final_art = gather_replay_artifacts(wd)
            if (
                final_art["summary"] is not None
                and set(final_art["sink_ids"]) == set(crash_ids)
                and not duplicate_values(final_art["sink_ids"])
            ):
                converged = True

            record(
                f"crash_{phase}_fault_injected",
                fired,
                "fault did not appear to fire or leave evidence",
            )
            record(
                f"crash_{phase}_converged",
                converged,
                f"rc={final_res['rc']} sink={final_art['sink_ids']}",
            )
            sok, smsg = check_sink_matches(
                final_art["summary"],
                final_art["sink_ids"],
                crash_ids,
                require_all=True,
            )
            record(f"crash_{phase}_sink_exactly_once", sok, smsg)

            same_terminal = (
                ctrl_art["summary"] is not None
                and final_art["summary"] is not None
                and terminal_counts_equal(
                    ctrl_art["summary"].get("terminal_counts"),
                    final_art["summary"].get("terminal_counts"),
                )
            )
            record(
                f"crash_{phase}_terminal_matches_control",
                same_terminal,
                f"control={ctrl_art['summary'].get('terminal_counts') if ctrl_art['summary'] else None} "
                f"recovered={final_art['summary'].get('terminal_counts') if final_art['summary'] else None}",
            )
            st_ok, st_msg = check_state_jobs_cover(
                final_art["db"], crash_ids, require_done=True
            )
            record(f"crash_{phase}_state_integrity", st_ok, st_msg)

        # 3. lease expiry takeover and stale-epoch rejection
        lease_specs = [
            {
                "order_id": f"ff-lease-{i:04d}",
                "tenant": f"tl{i%2}",
                "priority": 50,
                "arrival_ms": 0,
            }
            for i in range(3)
        ]
        lease_ids = [s["order_id"] for s in lease_specs]
        kill_f = factory.crash_fault("before_sink", lease_ids[0])
        kill_f["worker"] = "A"
        kill_f["worker_id"] = "A"
        kill_f["target_worker"] = "A"
        stale_f = factory.stale_fault(lease_ids[0], delay_ms=900)
        lease_sc = factory.make_scenario(
            "accept-lease-fencing",
            lease_specs,
            cfg={
                "duration_ms": 4000,
                "lease_ms": 300,
                "workers": 2,
                "partitions": 2,
                "metrics_interval_ms": 100,
                "default_delay_ms": 15,
                "max_in_memory_ready": 100,
            },
            faults=[kill_f, stale_f],
        )
        factory.apply_tenant_profiles(
            lease_sc,
            {
                "tl0": {"latency_ms": 15, "delay_ms": 15, "quota": 50},
                "tl1": {"latency_ms": 15, "delay_ms": 15, "quota": 50},
            },
            quotas={"tl0": 50, "tl1": 50},
        )
        lwd = tmp / "lease_fencing"
        first_lease, _ = run_replay(
            lease_sc, workspace, env, tmp, "lease-fencing.json", lwd, timeout=45
        )
        recovery_lease_sc = copy.deepcopy(lease_sc)
        # Remove kill but retain stale resume fault.
        recovery_lease_sc["faults"] = [copy.deepcopy(stale_f)]
        recovery_lease_sc["fault_plan"] = [copy.deepcopy(stale_f)]
        recovery_lease_sc["injections"] = [copy.deepcopy(stale_f)]
        for _ in range(3):
            art_now = gather_replay_artifacts(lwd)
            if set(art_now["sink_ids"]) == set(lease_ids) and not duplicate_values(art_now["sink_ids"]):
                break
            run_replay(
                recovery_lease_sc,
                workspace,
                env,
                tmp,
                "lease-recovery.json",
                lwd,
                timeout=45,
            )
        lease_art = gather_replay_artifacts(lwd)
        lease_sink_ok, lease_sink_msg = check_sink_matches(
            lease_art["summary"], lease_art["sink_ids"], lease_ids, require_all=True
        )
        record("lease_takeover_sink_exactly_once", lease_sink_ok, lease_sink_msg)

        lease_text = all_artifact_text(lwd).lower()
        lease_timeout_evidence = (
            string_contains_any(
                lease_text,
                [
                    "lease_timeout",
                    "lease timeout",
                    "lease_expired",
                    "lease expired",
                    "lease_reclaimed",
                    "lease reclaimed",
                    "takeover",
                    "fencing",
                ],
            )
            or bool(
                numeric_values_for_key_fragments(
                    {"metrics": lease_art["metrics"], "summary": lease_art["summary"]},
                    ["lease", "timeout"],
                )
            )
            or bool(
                numeric_values_for_key_fragments(
                    {"metrics": lease_art["metrics"], "summary": lease_art["summary"]},
                    ["lease", "reclaim"],
                )
            )
        )
        record(
            "lease_expiry_recovery_observed",
            lease_timeout_evidence,
            "no lease timeout/reclaim evidence found",
        )

        stale_evidence = string_contains_any(
            lease_text,
            [
                "stale",
                "old_epoch",
                "old epoch",
                "fenced",
                "fencing",
                "epoch_reject",
                "rejected",
                "epoch <",
            ],
        )
        epoch_gt_one = False
        if lease_art["db"]:
            try:
                tabs = sqlite_tables(lease_art["db"])
                con = sqlite_ro(lease_art["db"])
                try:
                    for low, actual in tabs.items():
                        if low in {"leases", "attempts", "partitions"}:
                            cols = table_columns(lease_art["db"], actual)
                            ecol = None
                            for c in cols:
                                if "epoch" in c or "fencing" in c or c in ("token", "fence"):
                                    ecol = c
                                    break
                            if ecol:
                                vals = con.execute(
                                    f'SELECT "{ecol}" FROM "{actual}"'
                                ).fetchall()
                                for r in vals:
                                    if isinstance(r[0], (int, float)) and r[0] >= 2:
                                        epoch_gt_one = True
                finally:
                    con.close()
            except Exception:
                pass
        record(
            "stale_epoch_write_rejected",
            stale_evidence or epoch_gt_one,
            "no stale-epoch rejection evidence and no fencing epoch >= 2",
        )
        lease_state_ok, lease_state_msg = check_state_jobs_cover(
            lease_art["db"], lease_ids, require_done=True
        )
        record("lease_fencing_state_intact", lease_state_ok, lease_state_msg)

        # 4. Slow tenant isolation, fairness, priority aging
        slow_specs = []
        slow_A_ids = []
        slow_B_ids = []
        slow_C_ids = []
        for i in range(4):
            oid = f"ff-slow-A-{i:04d}"
            slow_A_ids.append(oid)
            slow_specs.append({"order_id": oid, "tenant": "A", "priority": 50, "arrival_ms": 0})
        for i in range(12):
            oid = f"ff-slow-B-{i:04d}"
            slow_B_ids.append(oid)
            slow_specs.append({"order_id": oid, "tenant": "B", "priority": 50, "arrival_ms": 0})
        for i in range(8):
            oid = f"ff-slow-C-{i:04d}"
            slow_C_ids.append(oid)
            slow_specs.append({"order_id": oid, "tenant": "C", "priority": 1, "arrival_ms": 0})

        slow_sc = factory.make_scenario(
            "accept-slow-tenant",
            slow_specs,
            cfg={
                "duration_ms": 5000,
                "lease_ms": 500,
                "workers": 4,
                "partitions": 4,
                "metrics_interval_ms": 100,
                "default_delay_ms": 15,
                "aging_ms": 500,
                "max_wait_ms": 700,
                "max_wait_budget_ms": 1500,
                "tenant_p99_threshold_ms": 500,
                "max_in_memory_ready": 500,
            },
            faults=[],
        )
        factory.apply_tenant_profiles(
            slow_sc,
            {
                "A": {"latency_ms": 3000, "delay_ms": 3000, "quota": 1, "max_in_flight": 1},
                "B": {"latency_ms": 15, "delay_ms": 15, "quota": 100, "max_in_flight": 4},
                "C": {"latency_ms": 15, "delay_ms": 15, "quota": 100, "max_in_flight": 4},
            },
            quotas={"A": 1, "B": 100, "C": 100},
        )
        slow_sc["max_wait_budget_ms"] = 1500
        slow_sc["priority_aging"] = {
            "enabled": True,
            "aging_ms": 500,
            "max_wait_ms": 700,
            "max_wait_budget_ms": 1500,
        }
        slow_sc["starvation_budget_ms"] = 1500

        swd = tmp / "slow_tenant"
        slow_res, _ = run_replay(
            slow_sc, workspace, env, tmp, "slow-tenant.json", swd, timeout=50
        )
        slow_art = gather_replay_artifacts(swd)
        record(
            "slow_tenant_replay_exit_zero",
            slow_res["rc"] == 0,
            f"rc={slow_res['rc']} stderr={slow_res['stderr'][:400]}",
        )

        bc_expected = set(slow_B_ids) | set(slow_C_ids)
        bc_present = bc_expected.issubset(set(slow_art["sink_ids"]))
        no_dup_slow = not duplicate_values(slow_art["sink_ids"])
        record(
            "slow_tenant_BC_completed_no_duplicates",
            bc_present and no_dup_slow,
            f"missing={sorted(bc_expected - set(slow_art['sink_ids']))[:8]} dup={sorted(duplicate_values(slow_art['sink_ids']))[:5]}",
        )

        b_p99 = None
        if isinstance(slow_art["summary"], dict):
            tp = slow_art["summary"].get("tenant_p99_ms")
            if isinstance(tp, dict):
                for k in ("B", "tenant-B", "tenant_B"):
                    if isinstance(tp.get(k), (int, float)):
                        b_p99 = float(tp[k])
                        break
        if b_p99 is None:
            b_p99 = summary_tenant_metric(slow_art["summary"], "B", ["p99"])
        record(
            "slow_tenant_B_p99_within_threshold",
            b_p99 is not None and b_p99 <= 500.0,
            f"tenant B p99={b_p99} threshold=500",
        )

        # Try to prove C's wait budget through summary, state timestamps, or absence of starvation.
        c_wait = summary_tenant_metric(
            slow_art["summary"], "C", ["wait", "budget"]
        )
        if c_wait is None:
            c_wait = summary_tenant_metric(slow_art["summary"], "C", ["wait", "p99"])
        if c_wait is None and slow_art["db"]:
            ts = job_completion_timestamps(slow_art["db"], set(slow_C_ids))
            waits = []
            for _, (start, finish) in ts.items():
                sv = parse_time_value(start)
                fv = parse_time_value(finish)
                if sv is not None and fv is not None and fv >= sv:
                    waits.append((fv - sv) * (1000.0 if fv < 1e10 else 1.0))
            if waits:
                c_wait = max(waits)
        c_wait_ok = (c_wait is None) or (c_wait <= 1500.0 + 1e-6)
        c_completed = set(slow_C_ids).issubset(set(slow_art["sink_ids"]))
        record(
            "slow_tenant_low_priority_C_no_starvation",
            c_completed and c_wait_ok,
            f"C_completed={c_completed} wait={c_wait} budget=1500",
        )

        # 5. Runtime-driven rebalance: skewed vs stable
        skew_specs = []
        stable_specs = []
        for i in range(200):
            oid_s = f"ff-skew-{i:04d}"
            if i < 160:
                p = i % 2
                tenant = "hot0" if p == 0 else "hot1"
            else:
                p = 2 + (i % 6)
                tenant = f"cold{i%3}"
            skew_specs.append(
                {
                    "order_id": oid_s,
                    "tenant": tenant,
                    "priority": 50,
                    "arrival_ms": 0,
                    "partition": p,
                }
            )
            oid_t = f"ff-stable-{i:04d}"
            stable_specs.append(
                {
                    "order_id": oid_t,
                    "tenant": f"u{i%4}",
                    "priority": 50,
                    "arrival_ms": 0,
                    "partition": i % 8,
                }
            )

        skew_ids = [s["order_id"] for s in skew_specs]
        stable_ids = [s["order_id"] for s in stable_specs]
        rebalance_cfg = {
            "duration_ms": 9000,
            "lease_ms": 1000,
            "workers": 8,
            "partitions": 8,
            "window_ms": 300,
            "sustained_windows": 3,
            "cooldown_ms": 800,
            "max_rebalances": 4,
            "skew_threshold": 2.0,
            "metrics_interval_ms": 150,
            "default_delay_ms": 60,
            "max_in_memory_ready": 1000,
        }
        skew_sc = factory.make_scenario(
            "accept-skewed-rebalance",
            skew_specs,
            cfg=dict(rebalance_cfg),
            faults=[],
            extra_root={
                "skew": {
                    "hot_fraction": 0.8,
                    "hot_partitions": [0, 1],
                    "partition_count": 8,
                },
                "hot_fraction": 0.8,
                "hot_partitions": [0, 1],
                "partition_load_target_ratio": 3.0,
            },
        )
        factory.apply_tenant_profiles(
            skew_sc,
            {
                "hot0": {"latency_ms": 60, "delay_ms": 60, "quota": 1000},
                "hot1": {"latency_ms": 60, "delay_ms": 60, "quota": 1000},
                "cold0": {"latency_ms": 60, "delay_ms": 60, "quota": 1000},
                "cold1": {"latency_ms": 60, "delay_ms": 60, "quota": 1000},
                "cold2": {"latency_ms": 60, "delay_ms": 60, "quota": 1000},
            },
            quotas={},
        )
        skew_sc["rebalance_policy"] = {
            "ewma_alpha": 0.4,
            "sustained_windows": 3,
            "skew_threshold": 2.0,
            "cooldown_ms": 800,
            "max_rebalances": 4,
            "max_moves_per_event": 2,
            "target_ratio": 3.0,
        }

        skwd = tmp / "skew"
        skew_res, _ = run_replay(
            skew_sc, workspace, env, tmp, "skew.json", skwd, timeout=60
        )
        skew_art = gather_replay_artifacts(skwd)
        record(
            "skew_replay_exit_zero",
            skew_res["rc"] == 0,
            f"rc={skew_res['rc']} stderr={skew_res['stderr'][:400]}",
        )
        skew_sink_ok, skew_sink_msg = check_sink_matches(
            skew_art["summary"], skew_art["sink_ids"], skew_ids, require_all=True
        )
        record("skew_no_loss_or_duplicate", skew_sink_ok, skew_sink_msg)

        skew_reb = count_rebalances(skew_art["summary"])
        record(
            "skew_rebalance_count_bounded",
            skew_reb is not None and 1 <= skew_reb <= 4,
            f"rebalance_events={skew_reb}, required 1..4",
        )

        ratio_ok = False
        ratio_detail = "partition_load_history unavailable"
        if isinstance(skew_art["summary"], dict):
            snaps = extract_partition_load_snapshots(
                skew_art["summary"].get("partition_load_history")
            )
            if snaps:
                # After the initial sustained-overload phase, require a meaningful
                # post-adjustment window to reach the target ratio.
                candidates = []
                for idx, snap in enumerate(snaps):
                    if idx == 0 and len(snaps) > 2:
                        continue
                    r = partition_ratio_active(snap, min_total=3)
                    if r is not None:
                        candidates.append((idx, r, sum(snap)))
                if not candidates:
                    # Fall back to any active snapshot.
                    for idx, snap in enumerate(snaps):
                        r = partition_ratio_active(snap)
                        if r is not None:
                            candidates.append((idx, r, sum(snap)))
                if candidates:
                    # Final meaningful snapshot and any post-rebalance window both
                    # can demonstrate convergence; require the last meaningful one
                    # to be at/below threshold.
                    idx, r, tot = candidates[-1]
                    ratio_ok = r <= 3.0 + 1e-9
                    ratio_detail = f"final active load ratio={r:.3f}, total={tot}, snapshots={len(snaps)}"
        record("skew_post_rebalance_load_ratio", ratio_ok, ratio_detail)

        metrics_reb_ok, metrics_reb_msg = check_metrics_contract(
            skew_art["metrics_path"],
            skew_art["metrics"],
            skew_art["bad_metrics"],
            True,
        )
        record("skew_metrics_rebalance_evidence", metrics_reb_ok, metrics_reb_msg)

        stable_sc = factory.make_scenario(
            "accept-stable-no-rebalance",
            stable_specs,
            cfg={
                "duration_ms": 5000,
                "lease_ms": 1000,
                "workers": 8,
                "partitions": 8,
                "window_ms": 300,
                "sustained_windows": 3,
                "cooldown_ms": 800,
                "max_rebalances": 4,
                "skew_threshold": 2.0,
                "metrics_interval_ms": 150,
                "default_delay_ms": 60,
                "max_in_memory_ready": 1000,
            },
            faults=[],
            extra_root={
                "skew": {
                    "hot_fraction": 0.125,
                    "hot_partitions": list(range(8)),
                    "partition_count": 8,
                }
            },
        )
        factory.apply_tenant_profiles(
            stable_sc,
            {
                f"u{i}": {"latency_ms": 60, "delay_ms": 60, "quota": 1000}
                for i in range(4)
            },
            quotas={},
        )
        stable_sc["rebalance_policy"] = {
            "ewma_alpha": 0.4,
            "sustained_windows": 3,
            "skew_threshold": 2.0,
            "cooldown_ms": 800,
            "max_rebalances": 4,
            "target_ratio": 3.0,
        }
        stwd = tmp / "stable"
        stable_res, _ = run_replay(
            stable_sc, workspace, env, tmp, "stable.json", stwd, timeout=50
        )
        stable_art = gather_replay_artifacts(stwd)
        stable_reb = count_rebalances(stable_art["summary"])
        record(
            "stable_load_zero_rebalances",
            stable_res["rc"] == 0 and stable_reb == 0,
            f"rc={stable_res['rc']} rebalance_events={stable_reb}",
        )

        # 6. Memory budget, backpressure, high priority admission, quota restoration
        burst_specs = []
        high_ids = []
        low_ids = []
        for i in range(20):
            oid = f"ff-burst-high-{i:04d}"
            high_ids.append(oid)
            burst_specs.append(
                {
                    "order_id": oid,
                    "tenant": "H",
                    "priority": 100,
                    "arrival_ms": 0,
                }
            )
        for i in range(180):
            oid = f"ff-burst-low-{i:04d}"
            low_ids.append(oid)
            burst_specs.append(
                {
                    "order_id": oid,
                    "tenant": "L",
                    "priority": 1,
                    "arrival_ms": 0,
                }
            )
        burst_ids = high_ids + low_ids
        burst_sc = factory.make_scenario(
            "accept-burst-backpressure",
            burst_specs,
            cfg={
                "duration_ms": 5000,
                "lease_ms": 800,
                "workers": 8,
                "partitions": 8,
                "metrics_interval_ms": 100,
                "default_delay_ms": 20,
                "max_in_memory_ready": 32,
                "memory_budget": 32,
                "quota_restore_ms": 1200,
                "aging_ms": 500,
            },
            faults=[],
            extra_root={
                "quota_changes": [
                    {"at_ms": 0, "tenant_id": "L", "quota": 10},
                    {"at_ms": 1200, "tenant_id": "L", "quota": 200},
                ],
                "tenant_quota_schedule": {
                    "L": [[0, 10], [1200, 200]],
                    "H": [[0, 200], [1200, 200]],
                },
                "phases": [
                    {
                        "at_ms": 0,
                        "tenant_quotas": {"H": 200, "L": 10},
                        "memory_budget": 32,
                    },
                    {
                        "at_ms": 1200,
                        "tenant_quotas": {"H": 200, "L": 200},
                        "memory_budget": 32,
                    },
                ],
                "max_in_memory_ready": 32,
            },
        )
        factory.apply_tenant_profiles(
            burst_sc,
            {
                "H": {"latency_ms": 20, "delay_ms": 20, "quota": 200},
                "L": {"latency_ms": 20, "delay_ms": 20, "quota": 10},
            },
            quotas={"H": 200, "L": 10},
        )
        burst_sc["quota_restore_at_ms"] = 1200
        burst_sc["backpressure_policy"] = {
            "max_in_memory_ready": 32,
            "persist_overflow": True,
            "tenant_quotas": {"H": 200, "L": 10},
            "quota_restore_ms": 1200,
        }

        buwd = tmp / "burst"
        burst_res, _ = run_replay(
            burst_sc, workspace, env, tmp, "burst.json", buwd, timeout=50
        )
        burst_art = gather_replay_artifacts(buwd)
        record(
            "burst_replay_exit_zero",
            burst_res["rc"] == 0,
            f"rc={burst_res['rc']} stderr={burst_res['stderr'][:400]}",
        )
        burst_sink_ok, burst_sink_msg = check_sink_matches(
            burst_art["summary"], burst_art["sink_ids"], burst_ids, require_all=True
        )
        record("burst_all_jobs_complete_without_duplicates", burst_sink_ok, burst_sink_msg)

        max_ready = (
            burst_art["summary"].get("max_in_memory_ready")
            if isinstance(burst_art["summary"], dict)
            else None
        )
        ready_ok = isinstance(max_ready, (int, float)) and max_ready <= 32
        if ready_ok:
            vals = numeric_values_for_key_fragments(
                {"metrics": burst_art["metrics"]},
                ["in_memory_ready"],
            )
            if vals:
                ready_ok = max(vals) <= 32
        record(
            "burst_max_in_memory_ready_bounded",
            ready_ok,
            f"max_in_memory_ready={max_ready}, metric_values={vals if 'vals' in locals() else []}, limit=32",
        )

        burst_text = all_artifact_text(buwd).lower()
        backpressure_evidence = (
            string_contains_any(
                burst_text,
                [
                    "backpressure",
                    "back_pressure",
                    "overflow",
                    "deferred",
                    "quota_exceeded",
                    "quota exceeded",
                    "ready_limit",
                    "memory_budget",
                    "throttl",
                ],
            )
            and "quota" in burst_text
        )
        record(
            "burst_backpressure_and_quota_change_events_recorded",
            backpressure_evidence,
            "no backpressure/quota change evidence in summary/metrics/state",
        )

        # High-priority admission evidence: prefer completion timestamps, fall back to sink ordering.
        high_admitted = False
        high_detail = ""
        if burst_art["db"]:
            ts = job_completion_timestamps(burst_art["db"], set(high_ids + low_ids))
            high_fin = []
            low_fin = []
            for oid in high_ids:
                if oid in ts:
                    fv = parse_time_value(ts[oid][1])
                    if fv is not None:
                        high_fin.append(fv)
            for oid in low_ids:
                if oid in ts:
                    fv = parse_time_value(ts[oid][1])
                    if fv is not None:
                        low_fin.append(fv)
            if high_fin and low_fin:
                high_admitted = max(high_fin) < min(low_fin) or statistics.median(high_fin) < statistics.median(low_fin)
                high_detail = f"median_high={statistics.median(high_fin)} median_low={statistics.median(low_fin)}"
        if not high_detail and burst_art["sink_ids"]:
            positions = {}
            for idx, oid in enumerate(burst_art["sink_ids"]):
                if oid not in positions:
                    positions[oid] = idx
            hp = [positions[x] for x in high_ids if x in positions]
            lp = [positions[x] for x in low_ids if x in positions]
            if hp and lp:
                high_admitted = statistics.median(hp) < statistics.median(lp)
                high_detail = f"median_sink_pos_high={statistics.median(hp)} low={statistics.median(lp)}"
        record(
            "burst_high_priority_admitted",
            high_admitted,
            high_detail or "no evidence that high priority jobs were admitted ahead of low priority",
        )

        # 7. Documentation and repository deliverables
        all_text_files = find_files(
            workspace,
            lambda p: p.suffix.lower() in {".md", ".rst", ".txt", ".adr"}
            and p.stat().st_size <= 1_500_000,
            max_depth=7,
        )
        docs_blob = ""
        for p in all_text_files:
            try:
                docs_blob += "\n" + p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                pass
        docs_low = docs_blob.lower()

        readme_found = any(p.name.lower().startswith("readme") for p in all_text_files)
        adr_found = any(
            "adr" in str(p).lower()
            or "architecture decision" in (p.read_text(encoding="utf-8", errors="ignore").lower()[:1000] if p.exists() else "")
            for p in all_text_files
        )
        runbook_found = any(
            any(k in str(p).lower() for k in ("runbook", "operations", "ops", "playbook"))
            or "运行手册" in docs_low
            or "runbook" in docs_low
            for p in all_text_files
        )
        tests_found = bool(
            find_files(
                workspace,
                lambda p: p.suffix.lower() == ".py"
                and (p.name.startswith("test_") or p.name.endswith("_test.py")),
                max_depth=7,
            )
        )
        record("deliverable_readme", readme_found, "README not found")
        record("deliverable_adr", adr_found, "ADR not found")
        record(
            "deliverable_tests",
            tests_found,
            "automated test files not found",
        )
        record("deliverable_runbook", runbook_found, "runbook/operations document not found")

        required_doc_topics = {
            "state_machine_or_status": ["state machine", "状态机", "状态迁移"],
            "lease_and_fencing": ["lease", "租约", "fencing", "epoch"],
            "idempotency_or_dedup": ["idempoten", "dedup", "幂等", "去重", "exactly once"],
            "threshold_hysteresis_cooldown": ["hysteresis", "滞回", "cooldown", "冷却", "threshold", "阈值"],
            "migration_backup_rollback": ["migration", "迁移", "rollback", "回退", "backup", "备份"],
            "crash_recovery_drills": ["crash", "崩溃", "sigkill", "recovery", "恢复", "演练"],
            "v1_bottleneck_evidence": ["40000", "4万", "18", "single queue", "单队列"],
            "rebalance_data_evidence": ["evidence", "依据", "before", "调整前", "ewma"],
        }
        missing_topics = []
        # Each topic is satisfied by at least one alternative token, except compound topics
        # where all listed groups are approximated by checking the token list.
        for topic, tokens in required_doc_topics.items():
            if not any(tok.lower() in docs_low for tok in tokens):
                missing_topics.append(topic)
        # v1 bottleneck needs at least a number and a queue/duplicate indication.
        if not (
            any(x in docs_low for x in ("40000", "4万", "18s", "18 秒", "18ms"))
            and any(x in docs_low for x in ("queue", "队列", "duplicate", "重复"))
        ):
            if "v1_bottleneck_evidence" not in missing_topics:
                missing_topics.append("v1_bottleneck_evidence")
        record(
            "documented_architecture_and_operations",
            not missing_topics,
            "missing documented topics: " + ",".join(sorted(set(missing_topics))),
        )

    return 0 if not FAILURES else 1


if __name__ == "__main__":
    exit_code = 1
    try:
        exit_code = main()
    except Exception as exc:
        record("checker_unhandled_exception", False, f"{type(exc).__name__}: {exc}")
        traceback.print_exc(file=sys.stderr)
        exit_code = 1
    print(
        json.dumps(
            {
                "pass": len(FAILURES) == 0,
                "checks": CHECKS,
                "failures": FAILURES,
            },
            ensure_ascii=False,
        )
    )
    sys.exit(0 if len(FAILURES) == 0 else 1)
