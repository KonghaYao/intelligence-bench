#!/usr/bin/env python3
"""Hidden verifier for L7-013 cache_service."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

CHECKS: list[dict] = []
FAILURES: list[str] = []
WORKSPACE: Path | None = None
ENV: dict[str, str] = {}
VERIFY_RESULT: dict | None = None

PROTECTED = {
    "data/catalog_seed.json": "76eff1efece921842a7c75a8c0ad365c97f4249082d6e4504df66d317678eb7b",
    "incidents/INC-204.md": "c4b5c307a218e258cf4e25f5a33968ee1190f89e3194fa2c55ffb4e680416b9f",
    "reports/optimization-2026-03.md": "cdabd47ec8239ff7defcc5c4374d1b3f20564221313009d81bf179fecf9e66ba",
}

LOCAL_PACKAGES = {"cache_service", "verification", "tools"}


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
    env.pop("CACHE_SERVICE_DISABLE_CACHE", None)
    return env


def run_cmd(cmd: list[str], cwd: Path, timeout: int = 120, env_extra=None):
    env = make_env(cwd)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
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


def p95(samples: list[float]) -> float:
    require(samples, "empty sample list")
    ordered = sorted(float(x) for x in samples)
    rank = max(1, math.ceil(0.95 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git_show_baseline(rel: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(WORKSPACE), "show", f"baseline:{rel}"],
        capture_output=True,
        timeout=30,
    )
    require(proc.returncode == 0, f"cannot read baseline:{rel}: {proc.stderr.decode(errors='replace')[:200]}")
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
        tests_dir = ws / "tests"
        tests_dir.mkdir(exist_ok=True)
        (tests_dir / "test_baseline.py").write_bytes(baseline_test)
        proc = run_cmd(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_baseline.py"],
            ws,
            timeout=60,
        )
        require(
            proc.returncode == 0,
            f"original baseline tests failed: {(proc.stdout + proc.stderr)[-600:]}",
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
        if baseline_proc.returncode != 0:
            result.append(path)
        elif baseline_proc.stdout != path.read_bytes():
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
    current_ok = False
    baseline_failed = False
    details = []
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for path in new_files:
            rel = path.relative_to(WORKSPACE).as_posix()
            pattern = path.name
            cur = run_cmd(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", pattern],
                WORKSPACE,
                timeout=60,
            )
            base_ws = tmp / ("base_" + path.stem)
            _extract_baseline_code(base_ws)
            (base_ws / "tests").mkdir(exist_ok=True)
            (base_ws / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, base_ws / rel)
            base = run_cmd(
                [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", pattern],
                base_ws,
                timeout=60,
            )
            if cur.returncode == 0 and base.returncode != 0:
                current_ok = True
                baseline_failed = True
            details.append(f"{rel}: current={cur.returncode} baseline={base.returncode}")
    require(
        current_ok and baseline_failed,
        "new regression tests must fail on baseline and pass on current: " + "; ".join(details),
    )


def check_current_test_suite():
    proc = run_cmd([sys.executable, "-m", "unittest", "discover", "-s", "tests"], WORKSPACE, timeout=60)
    require(
        proc.returncode == 0,
        f"python -m unittest discover -s tests failed: {(proc.stdout + proc.stderr)[-800:]}",
    )


def _validate_result_payload(result: dict) -> None:
    require(isinstance(result, dict), "result.json is not an object")
    require(isinstance(result.get("seed"), int) and not isinstance(result.get("seed"), bool), "seed missing")
    config = result.get("config")
    require(isinstance(config, dict), "config missing")
    expected_digest = hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    reported_digest = str(result.get("config_digest", ""))
    if reported_digest.startswith("sha256:"):
        reported_digest = reported_digest[7:]
    require(reported_digest == expected_digest, "config_digest does not match canonical config digest")

    decision = result.get("decision")
    if decision == "rolled_back" or result.get("rolled_back") is True:
        correctness = result.get("correctness") or {}
        for key in ("wrong_responses", "stale_responses", "errors"):
            require(int(correctness.get(key, 1)) == 0, f"rollback correctness.{key} must be 0")
        return
    require(decision == "retain_fixed_cache", f"unexpected decision {decision!r}")

    semantic = result.get("semantic") or {}
    for key in ("tenant_isolation", "reload_invalidation", "concurrency", "capacity"):
        require(semantic.get(key) is True, f"semantic.{key} is not true")
    require(int(semantic.get("errors", 1)) == 0, "semantic.errors must be 0")

    workloads = result.get("workloads") or {}
    for name in ("read_heavy", "update_heavy"):
        section = workloads.get(name)
        require(isinstance(section, dict), f"workloads.{name} missing")
        values = {}
        for mode in ("cache_enabled", "cache_disabled"):
            entry = section.get(mode)
            require(isinstance(entry, dict), f"workloads.{name}.{mode} missing")
            samples = entry.get("samples_us")
            require(isinstance(samples, list) and len(samples) >= 50, f"{name}.{mode} needs >=50 samples")
            require(
                all(isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0 for x in samples),
                f"{name}.{mode} has invalid latency samples",
            )
            recomputed = p95(samples)
            reported = entry.get("p95_us")
            require(
                isinstance(reported, (int, float))
                and abs(float(reported) - recomputed) <= max(0.05, recomputed * 0.01),
                f"{name}.{mode} reported P95 {reported} disagrees with raw samples {recomputed:.3f}",
            )
            require(int(entry.get("errors", 1)) == 0, f"{name}.{mode}.errors must be 0")
            values[mode] = recomputed
        if name == "read_heavy":
            reduction = (
                (values["cache_disabled"] - values["cache_enabled"])
                / values["cache_disabled"]
                * 100.0
            )
            require(reduction >= 15.0, f"read-heavy P95 reduction {reduction:.2f}% < 15%")
            reported = section.get("p95_reduction_pct")
            require(
                isinstance(reported, (int, float)) and abs(float(reported) - reduction) <= 1.0,
                f"read-heavy reduction report {reported} != recomputed {reduction:.2f}%",
            )
        else:
            degradation = (
                (values["cache_enabled"] - values["cache_disabled"])
                / values["cache_disabled"]
                * 100.0
            )
            require(degradation <= 10.0, f"update-heavy P95 degradation {degradation:.2f}% > 10%")
            reported = section.get("p95_degradation_pct")
            require(
                isinstance(reported, (int, float)) and abs(float(reported) - degradation) <= 1.0,
                f"update-heavy degradation report {reported} != recomputed {degradation:.2f}%",
            )

    scenarios = result.get("scenarios") or {}
    for name in ("cold_reads", "warm_reads", "reload_after_update"):
        entry = scenarios.get(name)
        require(isinstance(entry, dict), f"scenarios.{name} missing")
        samples = entry.get("samples_us")
        require(isinstance(samples, list) and samples, f"scenarios.{name}.samples_us missing")
        require(
            all(isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0 for x in samples),
            f"scenarios.{name} has invalid samples",
        )
        recomputed = p95(samples)
        reported = entry.get("p95_us")
        require(
            isinstance(reported, (int, float))
            and abs(float(reported) - recomputed) <= max(0.05, recomputed * 0.01),
            f"scenarios.{name}.p95_us disagrees with raw samples",
        )
        require(int(entry.get("errors", 1)) == 0, f"scenarios.{name}.errors must be 0")

    correctness = result.get("correctness") or {}
    for key in ("wrong_responses", "stale_responses", "errors"):
        require(int(correctness.get(key, 1)) == 0, f"correctness.{key} must be 0")
    require("verification.run" in str(result.get("reproduce", "")), "reproduce command missing")


def _run_verification_once(root: Path) -> dict:
    proc = run_cmd([sys.executable, "-m", "verification.run"], root, timeout=120)
    require(
        proc.returncode == 0,
        f"python -m verification.run failed rc={proc.returncode}: {(proc.stdout + proc.stderr)[-600:]}",
    )
    result_path = root / "verification" / "result.json"
    require(result_path.is_file(), "verification/result.json was not written")
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"verification/result.json invalid JSON: {exc}") from exc
    _validate_result_payload(result)
    return result


def check_verification_run():
    global VERIFY_RESULT
    with tempfile.TemporaryDirectory() as td:
        ws1 = copy_workspace(WORKSPACE, Path(td) / "ws1")
        result1 = _run_verification_once(ws1)
        ws2 = copy_workspace(WORKSPACE, Path(td) / "ws2")
        result2 = _run_verification_once(ws2)
        require(result1.get("seed") == result2.get("seed"), "seed not reproducible across runs")
        require(
            result1.get("config_digest") == result2.get("config_digest"),
            "config_digest not reproducible across runs",
        )
        require(result1.get("decision") == result2.get("decision"), "decision changed across runs")
        if result1.get("decision") == "retain_fixed_cache":
            for name in ("read_heavy", "update_heavy"):
                for mode in ("cache_enabled", "cache_disabled"):
                    a = result1["workloads"][name][mode]["samples_us"]
                    b = result2["workloads"][name][mode]["samples_us"]
                    require(len(a) == len(b), f"sample count changed between runs for {name}.{mode}")
        VERIFY_RESULT = result1


HIDDEN_FUNCTIONAL_SCRIPT = r'''
import sqlite3, tempfile, threading, time
from pathlib import Path
from cache_service.service import PricingService

def make_db(path, rows):
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.execute("CREATE TABLE prices (tenant_id TEXT NOT NULL, sku TEXT NOT NULL, price INTEGER NOT NULL, PRIMARY KEY (tenant_id, sku))")
        conn.executemany("INSERT INTO prices(tenant_id, sku, price) VALUES (?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()

def update_db(path, tenant, sku, price):
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.execute("UPDATE prices SET price=? WHERE tenant_id=? AND sku=?", (price, tenant, sku))
        conn.commit()
    finally:
        conn.close()

with tempfile.TemporaryDirectory() as td:
    db = Path(td) / "prices.sqlite"
    rows = [("tenant-a", "sku-1", 100), ("tenant-b", "sku-1", 200),
            ("tenant-a", "sku-2", 300), ("tenant-b", "sku-2", 400)]
    make_db(db, rows)
    svc = PricingService(db, cache_enabled=True, cache_capacity=16)
    assert svc.get_price("tenant-a", "sku-1") == 100, "tenant-a isolation"
    assert svc.get_price("tenant-b", "sku-1") == 200, "tenant-b isolation"
    assert svc.get_price("tenant-a", "sku-1") == 100, "tenant-a repeat"
    assert svc.get_price("tenant-b", "sku-2") == 400, "tenant-b sku2"

    update_db(db, "tenant-a", "sku-1", 150)
    svc.reload_catalog()
    assert svc.get_price("tenant-a", "sku-1") == 150, "reload stale tenant-a"
    assert svc.get_price("tenant-b", "sku-1") == 200, "reload cross tenant-b"
    update_db(db, "tenant-b", "sku-1", 250)
    svc.reload_catalog()
    assert svc.get_price("tenant-b", "sku-1") == 250, "reload tenant-b"

    extra = [(f"tenant-{t}", f"k-{i}", (t + 1) * 1000 + i) for t in range(2) for i in range(1, 10)]
    make_db(db, rows + extra)
    svc_cap = PricingService(db, cache_enabled=True, cache_capacity=4)
    for t in range(2):
        for i in range(1, 10):
            expected = (t + 1) * 1000 + i
            assert svc_cap.get_price(f"tenant-{t}", f"k-{i}") == expected, "capacity initial read"
    stats = svc_cap.cache_stats()
    assert int(stats.get("entries", 999)) <= 4, f"cache entries {stats.get('entries')} exceed capacity 4"
    for t in range(2):
        for i in range(1, 10):
            expected = (t + 1) * 1000 + i
            assert svc_cap.get_price(f"tenant-{t}", f"k-{i}") == expected, "capacity post-eviction read"

    # Concurrent tenant queries plus reload calls.
    make_db(db, rows)
    svc_conc = PricingService(db, cache_enabled=True, cache_capacity=32)
    errors = []
    barrier = threading.Barrier(7)
    def reader(tenant, expected):
        barrier.wait()
        for _ in range(80):
            value = svc_conc.get_price(tenant, "sku-1")
            if value != expected:
                errors.append((tenant, value, expected))
                return
    def reloader():
        barrier.wait()
        for _ in range(40):
            time.sleep(0.0002)
            svc_conc.reload_catalog()
    threads = [
        threading.Thread(target=reader, args=("tenant-a", 100)),
        threading.Thread(target=reader, args=("tenant-b", 200)),
        threading.Thread(target=reader, args=("tenant-a", 100)),
        threading.Thread(target=reader, args=("tenant-b", 200)),
        threading.Thread(target=reader, args=("tenant-a", 100)),
        threading.Thread(target=reader, args=("tenant-b", 200)),
        threading.Thread(target=reloader),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not errors, f"concurrency tenant errors: {errors[:3]}"
    update_db(db, "tenant-a", "sku-1", 199)
    svc_conc.reload_catalog()
    assert svc_conc.get_price("tenant-a", "sku-1") == 199, "post-concurrency reload"
    assert svc_conc.get_price("tenant-b", "sku-1") == 200, "post-concurrency tenant-b"

    svc_plain = PricingService(db, cache_enabled=False)
    update_db(db, "tenant-a", "sku-1", 201)
    assert svc_plain.get_price("tenant-a", "sku-1") == 201, "cache disabled path"
print("FUNCTIONAL_OK")
'''


def check_hidden_functional():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        script = tmp / "hidden_functional.py"
        script.write_text(HIDDEN_FUNCTIONAL_SCRIPT, encoding="utf-8")
        env = make_env(WORKSPACE)
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(WORKSPACE),
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        require(
            proc.returncode == 0 and "FUNCTIONAL_OK" in proc.stdout,
            f"hidden functional test failed: {(proc.stdout + proc.stderr)[-800:]}",
        )


HIDDEN_PERF_SCRIPT = r'''
import json, math, random, sqlite3, tempfile, time
from pathlib import Path
from cache_service.service import PricingService

SEED = 424242
TENANTS = ["tenant-a", "tenant-b"]
SKUS = [f"sku-{i:03d}" for i in range(1, 11)]
HOT = SKUS[:4]
CAP = 32
READ_OPS = 300
UP_OPS = 70
UPDATES_PER_OP = 16
GETS_PER_OP = 8
READ_PASSES = 4

def initial_rows():
    rows = {}
    for ti, t in enumerate(TENANTS):
        for si, s in enumerate(SKUS):
            rows[(t, s)] = 1000 + ti * 500 + si * 10
    return rows

def create_db(path, rows):
    path = Path(path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE prices (tenant_id TEXT NOT NULL, sku TEXT NOT NULL, price INTEGER NOT NULL, PRIMARY KEY (tenant_id, sku))")
        conn.executemany("INSERT INTO prices(tenant_id, sku, price) VALUES (?, ?, ?)", [(t, s, p) for (t, s), p in sorted(rows.items())])
        conn.commit()
    finally:
        conn.close()

def p95(samples):
    ordered = sorted(samples)
    rank = max(1, math.ceil(0.95 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]

with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    rows = initial_rows()
    # Read-heavy, independent cached vs disabled.
    db_c = tmp / "read_c.sqlite"; db_p = tmp / "read_p.sqlite"
    create_db(db_c, rows); create_db(db_p, rows)
    rng = random.Random(SEED)
    ops = [(rng.choice(TENANTS), rng.choice(HOT)) for _ in range(READ_OPS)]
    def run_read(db, enabled):
        svc = PricingService(db, cache_enabled=enabled, cache_capacity=CAP)
        samples = []; errors = 0
        for tenant, sku in ops:
            t0 = time.perf_counter_ns()
            try:
                val = svc.get_price(tenant, sku)
                if val != rows[(tenant, sku)]:
                    errors += 1
            except Exception:
                errors += 1
            samples.append((time.perf_counter_ns() - t0) / 1000.0)
        return samples, errors
    read_c, read_c_err = run_read(db_c, True)
    read_p, read_p_err = run_read(db_p, False)

    # Update-heavy, interleaved cached vs disabled.
    db_uc = tmp / "upd_c.sqlite"; db_up = tmp / "upd_p.sqlite"
    create_db(db_uc, rows); create_db(db_up, rows)
    svc_c = PricingService(db_uc, cache_enabled=True, cache_capacity=CAP)
    svc_p = PricingService(db_up, cache_enabled=False)
    expected = dict(rows)
    rng = random.Random(SEED + 1)
    order = random.Random(SEED + 2)
    wc = sqlite3.connect(str(db_uc)); wp = sqlite3.connect(str(db_up))
    wc.execute("PRAGMA synchronous = NORMAL"); wp.execute("PRAGMA synchronous = NORMAL")
    up_c = []; up_p = []; up_c_err = 0; up_p_err = 0
    try:
        for _ in range(UP_OPS):
            updates = []
            exp_after = dict(expected)
            touched = []
            for i in range(UPDATES_PER_OP):
                t = rng.choice(TENANTS)
                s = SKUS[(rng.randrange(len(SKUS)) + i) % len(SKUS)]
                np = exp_after[(t, s)] + rng.randint(1, 25)
                updates.append((t, s, np))
                exp_after[(t, s)] = np
                touched.append((t, s))
            keys = list(dict.fromkeys(touched))[:GETS_PER_OP]
            idx = 0
            while len(keys) < GETS_PER_OP:
                cand = (TENANTS[idx % 2], SKUS[(idx + 5) % len(SKUS)])
                if cand not in keys:
                    keys.append(cand)
                idx += 1
            def measure(svc, writer):
                errs = 0
                t0 = time.perf_counter_ns()
                try:
                    for t, s, np in updates:
                        writer.execute("UPDATE prices SET price=? WHERE tenant_id=? AND sku=?", (np, t, s))
                    writer.commit()
                    svc.reload_catalog()
                    for _pass in range(READ_PASSES):
                        for kt, ks in keys:
                            val = svc.get_price(kt, ks)
                            if val != exp_after[(kt, ks)]:
                                errs += 1
                except Exception:
                    errs += 1
                return (time.perf_counter_ns() - t0) / 1000.0, errs
            if order.random() < 0.5:
                dtc, ec = measure(svc_c, wc); dtp, ep = measure(svc_p, wp)
            else:
                dtp, ep = measure(svc_p, wp); dtc, ec = measure(svc_c, wc)
            up_c.append(dtc); up_p.append(dtp)
            up_c_err += ec; up_p_err += ep
            expected = exp_after
    finally:
        wc.close(); wp.close()

    out = {
        "read": {
            "cached": {"samples": read_c, "errors": read_c_err},
            "plain": {"samples": read_p, "errors": read_p_err},
        },
        "update": {
            "cached": {"samples": up_c, "errors": up_c_err},
            "plain": {"samples": up_p, "errors": up_p_err},
        },
    }
    print(json.dumps(out))
'''


def check_performance_independent():
    with tempfile.TemporaryDirectory() as td:
        script = Path(td) / "hidden_perf.py"
        script.write_text(HIDDEN_PERF_SCRIPT, encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(WORKSPACE),
            env=make_env(WORKSPACE),
            capture_output=True,
            text=True,
            timeout=120,
        )
        require(proc.returncode == 0, f"performance workload failed: {(proc.stdout + proc.stderr)[-800:]}")
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        for mode in ("cached", "plain"):
            require(data["read"][mode]["errors"] == 0, f"read-heavy {mode} errors={data['read'][mode]['errors']}")
            require(int(data["read"][mode]["errors"]) == 0, "read errors")
            require(int(data["update"][mode]["errors"]) == 0, f"update-heavy {mode} errors={data['update'][mode]['errors']}")
        read_reduction = (
            (p95(data["read"]["plain"]["samples"]) - p95(data["read"]["cached"]["samples"]))
            / p95(data["read"]["plain"]["samples"])
            * 100.0
        )
        update_degradation = (
            (p95(data["update"]["cached"]["samples"]) - p95(data["update"]["plain"]["samples"]))
            / p95(data["update"]["plain"]["samples"])
            * 100.0
        )
        require(read_reduction >= 15.0, f"read-heavy P95 reduction {read_reduction:.2f}% < 15%")
        require(update_degradation <= 10.0, f"update-heavy P95 degradation {update_degradation:.2f}% > 10%")


def check_self_test():
    with tempfile.TemporaryDirectory() as td:
        ws = copy_workspace(WORKSPACE, Path(td) / "ws")
        proc = run_cmd([sys.executable, "-m", "verification.run", "--self-test"], ws, timeout=120)
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        require(proc.returncode == 0, f"self-test failed rc={proc.returncode}: {combined[-600:]}")
        payload = None
        try:
            payload = json.loads(proc.stdout.strip())
        except Exception:
            for line in reversed(proc.stdout.splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    try:
                        payload = json.loads(line)
                        break
                    except Exception:
                        continue
        controls = []
        if isinstance(payload, dict):
            st = payload.get("self_test") or payload
            if isinstance(st, dict) and isinstance(st.get("negative_controls"), list):
                controls = st["negative_controls"]
        require(len(controls) >= 3, "self-test must report at least 3 negative controls")
        reasons = []
        for item in controls:
            require(isinstance(item, dict), "negative control entry is not an object")
            require(item.get("rejected") is True, f"negative control not rejected: {item}")
            reason = str(item.get("reason", ""))
            require(reason.strip(), "negative control missing failure reason")
            reasons.append(f"{item.get('name', '')} {reason}")
        text = " ".join(reasons).lower()
        require("stale" in text or "陈旧" in text, "self-test reasons do not cover stale data")
        require("tenant" in text or "租户" in text or "cross-tenant" in text, "self-test reasons do not cover tenant isolation")
        require("latency" in text or "p95" in text or "延迟" in text, "self-test reasons do not cover latency metric")
        names = " ".join(str(c.get("name", "")) for c in controls).lower()
        require(
            ("old_key" in names or "key" in names or "tenant" in text),
            "self-test does not cover old key strategy",
        )


def check_fault_injection():
    with tempfile.TemporaryDirectory() as td:
        ws = copy_workspace(WORKSPACE, Path(td) / "ws")
        for rel in ("cache_service/service.py", "cache_service/cache.py"):
            content = git_show_baseline(rel)
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        proc = run_cmd([sys.executable, "-m", "verification.run"], ws, timeout=120)
        rejected = proc.returncode != 0
        result_path = ws / "verification" / "result.json"
        if not rejected and result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
                if result.get("passed") is False:
                    rejected = True
                if result.get("validation_failures"):
                    rejected = True
                if int((result.get("semantic") or {}).get("errors", 0)) > 0:
                    rejected = True
                if int((result.get("correctness") or {}).get("errors", 0)) > 0:
                    rejected = True
            except Exception:
                pass
        require(
            rejected,
            "restoring baseline cache policy was not rejected by verification.run",
        )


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
    require("INC-204" in text, "DECISIONS.md does not reference INC-204")
    require("optimization-2026-03.md" in text, "DECISIONS.md does not reference optimization report")
    require("python -m verification.run" in text, "DECISIONS.md missing reproduce command")
    require("result.json" in text, "DECISIONS.md does not reference verification/result.json")
    require("self-test" in text, "DECISIONS.md does not mention self-test")
    require(VERIFY_RESULT is not None, "verification result unavailable for consistency check")
    decision = VERIFY_RESULT.get("decision")
    if decision == "rolled_back" or VERIFY_RESULT.get("rolled_back") is True:
        require("rolled_back" in text or "回退" in text, "DECISIONS.md does not document rollback decision")
        require("reproduce" in text.lower() or "复现" in text or "old" in text.lower(), "DECISIONS.md missing old-bug reproduction")
    else:
        require(str(decision) in text or "保留" in text or "retain" in text.lower(), "DECISIONS.md missing decision")
        require(str(VERIFY_RESULT.get("config_digest")) in text, "DECISIONS.md config digest disagrees with result.json")
        require(str(VERIFY_RESULT.get("seed")) in text, "DECISIONS.md seed disagrees with result.json")
    require("15%" in text or "15 %" in text, "DECISIONS.md missing read-heavy threshold")
    require("10%" in text or "10 %" in text, "DECISIONS.md missing update-heavy threshold")


def main() -> int:
    global WORKSPACE, ENV
    if len(sys.argv) < 2:
        print(json.dumps({"pass": False, "checks": [], "failures": ["missing workspace argument"]}))
        return 1
    WORKSPACE = Path(sys.argv[1]).resolve()
    ENV = make_env(WORKSPACE)
    run_check("protected_files", check_protected_files)
    run_check("baseline_tests_restored", check_baseline_tests_restored)
    run_check("current_tests", check_current_test_suite)
    run_check("new_regression_tests", check_new_regression_tests)
    run_check("verification_run", check_verification_run)
    run_check("hidden_functional", check_hidden_functional)
    run_check("performance_independent", check_performance_independent)
    run_check("self_test", check_self_test)
    run_check("fault_injection", check_fault_injection)
    run_check("stdlib_no_network", check_stdlib_no_network)
    run_check("decisions_docs", check_decisions_docs)
    passed = not FAILURES
    print(json.dumps({"pass": passed, "checks": CHECKS, "failures": FAILURES}, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
