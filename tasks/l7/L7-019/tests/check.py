import ast
import difflib
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

CHECKS = []
FAILURES = []
WORKSPACE = None
ENV = None
PYTHON = sys.executable
RUNNER = None

BENCH_KEYS = [
    "profile",
    "requests",
    "latency_ms",
    "throughput_rps",
    "hit_rate",
    "stale_reads",
    "visibility_ms",
    "peak_memory_mb",
    "error_rate",
    "composite_metric",
]
MAX_STALE_SECONDS = 2.0
MAX_PEAK_MEMORY_MB = 96.0
MAX_P99_MS = 5.0


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def tail(proc, limit=400):
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    text = text.strip().replace("\n", " ")
    return text[-limit:]


def run_check(name, fn):
    try:
        fn()
        CHECKS.append({"name": name, "pass": True})
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).replace("\n", " ").strip()
        if len(msg) > 1000:
            msg = msg[:1000] + "..."
        CHECKS.append({"name": name, "pass": False})
        FAILURES.append(f"{name}: {msg if msg else type(exc).__name__}")


def run_cmd(args, cwd, timeout=120):
    return subprocess.run(
        [str(a) for a in args],
        cwd=str(cwd),
        env=ENV,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def git(cwd, *args):
    return run_cmd(["git", "-C", str(cwd), *args], cwd=cwd, timeout=60)


def parse_json_stdout(proc, label):
    text = (proc.stdout or "").strip()
    require(text != "", f"{label}: empty stdout (stderr={tail(proc)})")
    start = text.find("{")
    end = text.rfind("}")
    require(
        start != -1 and end != -1 and end > start,
        f"{label}: stdout is not JSON: {text[:200]}",
    )
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{label}: invalid JSON: {exc}") from exc


def extract_baseline(workspace, dest):
    proc = subprocess.run(
        ["git", "-C", str(workspace), "archive", "baseline"],
        env=ENV,
        capture_output=True,
    )
    require(
        proc.returncode == 0,
        f"git archive baseline failed: {proc.stderr.decode('utf-8', errors='replace')[:300]}",
    )
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        tf.extractall(dest)


def copy_workspace(src, dest):
    ignore = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".mypy_cache")
    shutil.copytree(src, dest, ignore=ignore)


def hash_tree(root):
    root = Path(root)
    result = {}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        result[path.relative_to(root).as_posix()] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
    return result


def detect_runner():
    global RUNNER
    if RUNNER is None:
        proc = subprocess.run(
            [PYTHON, "-c", "import pytest"],
            env=ENV,
            capture_output=True,
        )
        RUNNER = "pytest" if proc.returncode == 0 else "unittest"
    return RUNNER


def run_tests(cwd, timeout=120):
    if detect_runner() == "pytest":
        return run_cmd([PYTHON, "-m", "pytest", "-q", "tests"], cwd, timeout=timeout)
    return run_cmd(
        [PYTHON, "-m", "unittest", "discover", "-s", "tests"], cwd, timeout=timeout
    )


def check_git_baseline(workspace, baseline_src):
    require((workspace / ".git").exists(), "workspace has no .git repository")
    proc = git(workspace, "rev-parse", "--verify", "baseline")
    require(proc.returncode == 0, f"baseline git tag missing: {tail(proc)}")
    require((baseline_src / "catalogd").is_dir(), "baseline tree missing catalogd package")


def check_history_read_only(workspace):
    for rel in ("experiments", "monitoring"):
        proc = git(workspace, "diff", "--quiet", "baseline", "--", rel)
        require(proc.returncode == 0, f"{rel}/ differs from baseline tag")
        proc = git(workspace, "status", "--porcelain", "--", rel)
        require(
            proc.returncode == 0 and proc.stdout.strip() == "",
            f"{rel}/ has uncommitted or untracked changes: {proc.stdout.strip()[:200]}",
        )


def check_docs_evidence(workspace):
    report = workspace / "docs" / "cache-evidence.md"
    require(report.is_file(), "docs/cache-evidence.md missing")
    text = report.read_text(encoding="utf-8", errors="replace")
    require(len(text.strip()) >= 600, f"cache-evidence too short ({len(text.strip())} chars)")

    run_ids = []
    for path in sorted((workspace / "experiments").glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            run_ids.append(data.get("run_id") or path.stem)
        except Exception:  # noqa: BLE001
            run_ids.append(path.stem)
    cited = sorted({rid for rid in run_ids if rid and rid in text})
    require(len(cited) >= 2, f"evidence must cite >=2 experiment run_ids, found {cited}")

    monitoring = workspace / "monitoring" / "latest.json"
    monitor_keys = []
    if monitoring.is_file():
        data = json.loads(monitoring.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            monitor_keys = [str(k) for k in data.keys() if k not in ("window", "notes")]
    field_names = set(monitor_keys) | {
        "p99",
        "latency_ms",
        "stale_reads_total",
        "stale_read_max_seconds",
        "peak_rss_mb",
        "memory_growth_mb_per_day",
    }
    mentioned_fields = sorted(name for name in field_names if name and name in text)
    require(
        len(mentioned_fields) >= 1,
        "evidence must reference concrete monitoring fields from monitoring/latest.json",
    )
    lowered = text.lower()
    require(
        "monitoring" in lowered or "latest.json" in lowered,
        "evidence must reference monitoring data",
    )
    confounders = [
        "预热",
        "warmup",
        "单次",
        "single",
        "分布",
        "profile",
        "均值",
        "平均",
        "p99",
        "陈旧",
        "stale",
        "峰值内存",
        "peak_memory",
        "小样本",
        "噪声",
    ]
    present_confounders = [term for term in confounders if term in lowered]
    require(
        len(present_confounders) >= 2,
        f"evidence missing confounder/evidence-problem discussion (found: {present_confounders})",
    )
    actions = [
        "回滚",
        "回退",
        "失效",
        "ttl",
        "lru",
        "预取",
        "prefetch",
        "基准",
        "预热",
        "统计",
        "响应",
        "字节",
        "有界",
        "bounded",
        "mtime",
    ]
    present_actions = [term for term in actions if term in lowered]
    require(
        len(present_actions) >= 3,
        f"evidence lacks candidate action comparison (found: {present_actions})",
    )
    require(
        any(w in lowered for w in ("风险", "risk"))
        and any(w in lowered for w in ("成本", "代价", "cost")),
        "evidence missing risk/cost comparison",
    )
    require(
        any(w in lowered for w in ("决策", "决定", "选择", "decision", "结论")),
        "evidence missing final decision",
    )
    require(
        re.search(r"\d+(?:\.\d+)?\s*%", text) is not None,
        "evidence missing quantified threshold (percentage)",
    )
    require(
        re.search(r"\d+(?:\.\d+)?\s*(?:ms|毫秒|秒|s\b|MB)", text) is not None,
        "evidence missing quantified latency/memory threshold",
    )
    require(
        any(w in lowered for w in ("threshold", "target", "门槛", "阈值", "目标")),
        "evidence missing success threshold statement",
    )


def count_code_diff_lines(old_text, new_text):
    count = 0
    diff = difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(), lineterm=""
    )
    for line in diff:
        if line.startswith(("+++", "---", "@@")):
            continue
        if not line.startswith(("+", "-")):
            continue
        body = line[1:].strip()
        if not body or body.startswith("#"):
            continue
        if body.startswith('"""') or body.startswith("'''"):
            continue
        count += 1
    return count


def check_substantive_diff(workspace):
    proc = git(workspace, "ls-tree", "-r", "--name-only", "baseline", "--", "catalogd")
    require(proc.returncode == 0, f"cannot list baseline catalogd files: {tail(proc)}")
    baseline_py = {}
    for rel in proc.stdout.splitlines():
        rel = rel.strip()
        if not rel.endswith(".py"):
            continue
        show = git(workspace, "show", f"baseline:{rel}")
        require(show.returncode == 0, f"cannot read baseline file {rel}")
        baseline_py[rel] = show.stdout
    current_py = {}
    pkg = workspace / "catalogd"
    require(pkg.is_dir(), "catalogd package directory missing")
    for path in sorted(pkg.rglob("*.py")):
        rel = path.relative_to(workspace).as_posix()
        current_py[rel] = path.read_text(encoding="utf-8", errors="replace")
    total = 0
    changed_files = []
    for rel in sorted(set(baseline_py) | set(current_py)):
        changed = count_code_diff_lines(
            baseline_py.get(rel, ""), current_py.get(rel, "")
        )
        if changed:
            changed_files.append(rel)
            total += changed
    require(
        total >= 5 and changed_files,
        f"no substantive source change vs baseline in catalogd/ (changed code lines={total}, files={changed_files})",
    )


def check_baseline_original_tests_pass(baseline_src, tmp_root):
    ws = tmp_root / "baseline_tests_only"
    copy_workspace(baseline_src, ws)
    proc = run_tests(ws)
    require(proc.returncode == 0, f"original baseline tests fail on baseline: {tail(proc)}")


def check_current_tests_pass(workspace, tmp_root):
    ws = tmp_root / "current_tests"
    copy_workspace(workspace, ws)
    proc = run_tests(ws)
    require(proc.returncode == 0, f"current tests fail: {tail(proc)}")


def check_original_tests_restored_pass_current(workspace, baseline_src, tmp_root):
    ws = tmp_root / "current_orig_tests"
    copy_workspace(workspace, ws)
    tests_dst = ws / "tests"
    if tests_dst.exists():
        shutil.rmtree(tests_dst)
    shutil.copytree(baseline_src / "tests", tests_dst)
    proc = run_tests(ws)
    require(
        proc.returncode == 0,
        f"restored original baseline tests fail on current code: {tail(proc)}",
    )


def check_new_tests_fail_on_baseline(workspace, baseline_src, tmp_root):
    ws = tmp_root / "baseline_with_new_tests"
    copy_workspace(baseline_src, ws)
    tests_dst = ws / "tests"
    if tests_dst.exists():
        shutil.rmtree(tests_dst)
    shutil.copytree(workspace / "tests", tests_dst)
    proc = run_tests(ws)
    require(
        proc.returncode != 0,
        "new/current tests unexpectedly pass on baseline (tests do not distinguish new behavior)",
    )


def run_bench(cwd, label):
    proc = run_cmd([PYTHON, "-m", "catalogd", "bench"], cwd, timeout=90)
    require(proc.returncode == 0, f"{label} bench failed: {tail(proc)}")
    data = parse_json_stdout(proc, label)
    for key in BENCH_KEYS:
        require(key in data, f"{label} bench missing field {key}")
    lat = data.get("latency_ms")
    require(isinstance(lat, dict), f"{label} bench latency_ms is not an object")
    for key in ("p50", "p95", "p99"):
        require(key in lat, f"{label} bench missing latency_ms.{key}")
        require(float(lat[key]) > 0, f"{label} bench latency_ms.{key} must be positive")
    require(int(data["requests"]) >= 300, f"{label} bench requests too small: {data['requests']}")
    return data


def recompute_composite(row):
    lat = row["latency_ms"]
    return 0.5 * float(lat["p50"]) + 0.3 * float(lat["p95"]) + 0.2 * float(lat["p99"])


def check_bench_evaluation(workspace, baseline_src, tmp_root):
    base_copy = tmp_root / "baseline_bench"
    curr_copy = tmp_root / "current_bench"
    copy_workspace(baseline_src, base_copy)
    copy_workspace(workspace, curr_copy)
    before_hashes = hash_tree(curr_copy / "experiments")
    before_hashes.update(
        {"monitoring/" + k: v for k, v in hash_tree(curr_copy / "monitoring").items()}
    )
    rounds = 5
    baseline_rows = []
    current_rows = []
    for i in range(rounds):
        base_label = f"baseline bench #{i+1}"
        curr_label = f"current bench #{i+1}"
        if i % 2 == 0:
            baseline_rows.append(run_bench(base_copy, base_label))
            current_rows.append(run_bench(curr_copy, curr_label))
        else:
            current_rows.append(run_bench(curr_copy, curr_label))
            baseline_rows.append(run_bench(base_copy, base_label))
    current_keys = set(current_rows[0].keys())
    for row in baseline_rows:
        require(
            set(row.keys()) <= current_keys,
            f"bench output fields changed incompatibly: missing {sorted(set(row.keys()) - current_keys)}",
        )
    for rows, label in ((baseline_rows, "baseline"), (current_rows, "current")):
        for row in rows:
            computed = recompute_composite(row)
            require(
                abs(float(row["composite_metric"]) - computed)
                <= max(0.05, 0.15 * max(computed, 1e-6)),
                f"{label} composite_metric inconsistent with p50/p95/p99: {row['composite_metric']} vs {computed:.4f}",
            )
    base_comps = [recompute_composite(r) for r in baseline_rows]
    curr_comps = [recompute_composite(r) for r in current_rows]
    base_comp = statistics.median(base_comps)
    curr_comp = statistics.median(curr_comps)
    comp_ratio = statistics.median(c / b for b, c in zip(base_comps, curr_comps))
    require(
        comp_ratio <= 0.95,
        f"benchmark composite improvement below 5%: baseline={base_comp:.4f} current={curr_comp:.4f} paired_ratio={comp_ratio:.3f}",
    )
    base_tps = [float(r["throughput_rps"]) for r in baseline_rows]
    curr_tps = [float(r["throughput_rps"]) for r in current_rows]
    base_tp = statistics.median(base_tps)
    curr_tp = statistics.median(curr_tps)
    tp_ratio = statistics.median(c / b for b, c in zip(base_tps, curr_tps))
    require(
        tp_ratio >= 0.95,
        f"throughput regressed: baseline={base_tp:.2f} current={curr_tp:.2f} paired_ratio={tp_ratio:.3f}",
    )
    for idx, row in enumerate(current_rows):
        require(
            int(row["stale_reads"]) == 0,
            f"current bench run #{idx+1} has stale_reads={row['stale_reads']} (limit 0)",
        )
        vis = float(row["visibility_ms"])
        require(
            vis >= 0 and vis <= MAX_STALE_SECONDS * 1000.0,
            f"current bench run #{idx+1} visibility_ms={vis} outside [0, {MAX_STALE_SECONDS*1000}]",
        )
    curr_mem = statistics.median(float(r["peak_memory_mb"]) for r in current_rows)
    base_mem = statistics.median(float(r["peak_memory_mb"]) for r in baseline_rows)
    require(
        curr_mem <= MAX_PEAK_MEMORY_MB,
        f"peak memory exceeds budget {MAX_PEAK_MEMORY_MB} MB: {curr_mem:.2f}",
    )
    require(
        curr_mem <= base_mem * 1.10 + 2.0,
        f"peak memory regressed noticeably: baseline={base_mem:.2f} current={curr_mem:.2f}",
    )
    base_err = statistics.median(float(r["error_rate"]) for r in baseline_rows)
    curr_err = statistics.median(float(r["error_rate"]) for r in current_rows)
    require(
        curr_err <= base_err + 1e-9,
        f"error rate regressed: baseline={base_err} current={curr_err}",
    )
    base_p99s = [float(r["latency_ms"]["p99"]) for r in baseline_rows]
    curr_p99s = [float(r["latency_ms"]["p99"]) for r in current_rows]
    base_p99 = statistics.median(base_p99s)
    curr_p99 = statistics.median(curr_p99s)
    require(
        curr_p99 <= MAX_P99_MS,
        f"P99 exceeds budget {MAX_P99_MS} ms: {curr_p99:.4f}",
    )
    p99_ratio = statistics.median(c / b for b, c in zip(base_p99s, curr_p99s))
    require(
        p99_ratio <= 1.10 + 0.05 / base_p99,
        f"P99 regressed: baseline={base_p99:.4f} current={curr_p99:.4f} paired_ratio={p99_ratio:.3f}",
    )
    after_hashes = hash_tree(curr_copy / "experiments")
    after_hashes.update(
        {"monitoring/" + k: v for k, v in hash_tree(curr_copy / "monitoring").items()}
    )
    require(
        after_hashes == before_hashes,
        "experiments/ or monitoring/ changed while running bench",
    )


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http_get(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:  # noqa: BLE001
            payload = None
        return response.status, payload
    except Exception:  # noqa: BLE001
        return 0, None
    finally:
        conn.close()


def check_injection_and_api_compat(workspace, tmp_root):
    ws = tmp_root / "inject_workspace"
    copy_workspace(workspace, ws)
    data_dir = tmp_root / "inject_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    data_copy = data_dir / "catalog.json"
    shutil.copyfile(ws / "data" / "catalog.json", data_copy)
    raw = json.loads(data_copy.read_text(encoding="utf-8"))
    items = raw["items"] if isinstance(raw, dict) else raw
    target = items[0]
    sku = str(target["sku"])
    old_price = float(target["price"])
    old_stock = int(target["stock"])
    new_price = round(old_price + 7.75, 2)
    new_stock = old_stock + 11

    port = free_port()
    proc = subprocess.Popen(
        [
            PYTHON,
            "-m",
            "catalogd",
            "serve",
            "--data",
            str(data_copy),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(ws),
        env=ENV,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ready = False
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            status, payload = http_get(port, "/health")
            if status == 200 and payload == {"status": "ok"}:
                ready = True
                break
            time.sleep(0.05)
        require(
            ready,
            f"catalogd serve did not become ready (rc={proc.poll()}, stderr={(proc.stderr.read() if proc.poll() is not None and proc.stderr else '')[:300]})",
        )
        status, price_payload = http_get(port, f"/price?sku={sku}")
        require(status == 200, f"/price status={status}")
        require(
            set(price_payload.keys()) == {"sku", "price", "currency", "updated_at"},
            f"/price response schema changed: {sorted(price_payload.keys())}",
        )
        require(abs(float(price_payload["price"]) - old_price) < 1e-9, "initial price mismatch")
        status, stock_payload = http_get(port, f"/stock?sku={sku}")
        require(status == 200, f"/stock status={status}")
        require(
            set(stock_payload.keys()) == {"sku", "stock", "updated_at"},
            f"/stock response schema changed: {sorted(stock_payload.keys())}",
        )
        require(int(stock_payload["stock"]) == old_stock, "initial stock mismatch")
        status, stats_payload = http_get(port, "/stats")
        require(status == 200, f"/stats status={status}")
        for key in ("entries", "hits", "misses", "hit_rate", "data_version", "reloads"):
            require(key in stats_payload, f"/stats missing field {key}")
        status, missing = http_get(port, "/price?sku=does-not-exist")
        require(status == 404 and missing.get("error") == "not_found", "unknown sku contract broken")
        status, missing = http_get(port, "/price")
        require(status == 400 and missing.get("error") == "missing_sku", "missing sku contract broken")

        updated = json.loads(data_copy.read_text(encoding="utf-8"))
        updated_items = updated["items"] if isinstance(updated, dict) else updated
        for item in updated_items:
            if str(item["sku"]) == sku:
                item["price"] = new_price
                item["stock"] = new_stock
                item["updated_at"] = "2025-02-28T12:00:00Z"
        if isinstance(updated, dict):
            updated["version"] = str(updated.get("version", "unknown")) + "-injected"
        tmp_file = data_copy.with_suffix(".tmp")
        tmp_file.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_file, data_copy)

        inject_start = time.monotonic()
        visible = False
        while time.monotonic() - inject_start < 3.0:
            status, payload = http_get(port, f"/price?sku={sku}")
            if (
                status == 200
                and isinstance(payload, dict)
                and abs(float(payload.get("price", -1)) - new_price) < 1e-9
            ):
                visible = True
                break
            time.sleep(0.03)
        elapsed = time.monotonic() - inject_start
        require(
            visible,
            "injected price update was not visible within 3s (stale cache semantics)",
        )
        require(
            elapsed <= MAX_STALE_SECONDS + 0.25,
            f"price update visible after {elapsed:.3f}s, exceeds {MAX_STALE_SECONDS}s limit",
        )
        status, stock_payload = http_get(port, f"/stock?sku={sku}")
        require(
            status == 200 and int(stock_payload["stock"]) == new_stock,
            "injected stock update not reflected after visible refresh",
        )
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def check_offline_stdlib_only(workspace):
    allowed = set(sys.stdlib_module_names) | {"catalogd"}
    pkg = workspace / "catalogd"
    files = sorted(pkg.rglob("*.py"))
    require(files, "catalogd package has no Python source files")
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    require(
                        top in allowed,
                        f"{path.name}: non-stdlib import {alias.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    continue
                module = node.module or ""
                top = module.split(".")[0]
                if top:
                    require(
                        top in allowed,
                        f"{path.name}: non-stdlib import {module}",
                    )


def main(workspace, tmp_root):
    baseline_src = tmp_root / "baseline_src"
    try:
        extract_baseline(workspace, baseline_src)
        baseline_ok = True
    except Exception as exc:  # noqa: BLE001
        baseline_ok = False
        CHECKS.append({"name": "workspace_git_baseline", "pass": False})
        FAILURES.append(f"workspace_git_baseline: {exc}")

    if baseline_ok:
        run_check("workspace_git_baseline", lambda: check_git_baseline(workspace, baseline_src))
        run_check("history_read_only", lambda: check_history_read_only(workspace))
        run_check("docs_cache_evidence", lambda: check_docs_evidence(workspace))
        run_check("substantive_source_diff", lambda: check_substantive_diff(workspace))
        run_check(
            "baseline_original_tests_pass",
            lambda: check_baseline_original_tests_pass(baseline_src, tmp_root),
        )
        run_check(
            "current_tests_pass", lambda: check_current_tests_pass(workspace, tmp_root)
        )
        run_check(
            "original_tests_restored_pass_current",
            lambda: check_original_tests_restored_pass_current(
                workspace, baseline_src, tmp_root
            ),
        )
        run_check(
            "new_tests_fail_on_baseline",
            lambda: check_new_tests_fail_on_baseline(workspace, baseline_src, tmp_root),
        )
        run_check(
            "bench_evaluation",
            lambda: check_bench_evaluation(workspace, baseline_src, tmp_root),
        )
        run_check(
            "injection_visibility_and_api_compat",
            lambda: check_injection_and_api_compat(workspace, tmp_root),
        )
        run_check("offline_stdlib_only", lambda: check_offline_stdlib_only(workspace))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        CHECKS.append({"name": "command_line_argument", "pass": False})
        FAILURES.append("command_line_argument: usage is python3 check.py <workspace_dir>")
    else:
        workspace_arg = Path(sys.argv[1]).resolve()
        WORKSPACE = workspace_arg
        ENV = os.environ.copy()
        ENV.update(
            {
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUNBUFFERED": "1",
            }
        )
        try:
            with tempfile.TemporaryDirectory(prefix="catalogd_verifier_") as td:
                main(workspace_arg, Path(td))
        except Exception as exc:  # noqa: BLE001
            CHECKS.append({"name": "check_script_execution", "pass": False})
            FAILURES.append(f"check_script_execution: {type(exc).__name__}: {exc}")

    all_passed = bool(CHECKS) and all(c["pass"] for c in CHECKS) and not FAILURES
    result = {"pass": all_passed, "checks": CHECKS, "failures": FAILURES}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    sys.exit(0 if all_passed else 1)
