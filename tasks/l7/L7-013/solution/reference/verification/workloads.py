"""Reproducible workloads and validators for cache_service."""

from __future__ import annotations

import math
import random
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

TENANTS = ["tenant-a", "tenant-b"]
SKUS = [f"sku-{i:03d}" for i in range(1, 13)]
HOT_SKUS = SKUS[:4]
CACHE_CAPACITY = 32

CONFIG = {
    "seed": 20260313,
    "tenants": TENANTS,
    "skus_per_tenant": len(SKUS),
    "read_heavy": {"operations": 400, "hot_skus_per_tenant": len(HOT_SKUS)},
    "update_heavy": {
        "operations": 80,
        "updates_per_operation": 16,
        "gets_per_operation": 8,
        "read_passes": 4,
    },
    "cache_capacity": CACHE_CAPACITY,
    "p95_method": "nearest-rank",
    "thresholds": {
        "read_p95_reduction_pct_min": 15.0,
        "update_p95_degradation_pct_max": 10.0,
    },
}


def p95(samples: list[float]) -> float:
    if not samples:
        return float("inf")
    ordered = sorted(samples)
    rank = max(1, math.ceil(0.95 * len(ordered)))
    return float(ordered[min(rank, len(ordered)) - 1])


def initial_rows() -> dict[tuple[str, str], int]:
    rows: dict[tuple[str, str], int] = {}
    for ti, tenant in enumerate(TENANTS):
        for si, sku in enumerate(SKUS):
            rows[(tenant, sku)] = 1000 + ti * 500 + si * 10
    return rows


def create_db(db_path: str | Path, rows: dict[tuple[str, str], int]) -> None:
    path = Path(db_path)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.execute(
            "CREATE TABLE prices ("
            "tenant_id TEXT NOT NULL, sku TEXT NOT NULL, price INTEGER NOT NULL, "
            "PRIMARY KEY (tenant_id, sku))"
        )
        conn.executemany(
            "INSERT INTO prices(tenant_id, sku, price) VALUES (?, ?, ?)",
            [(t, s, p) for (t, s), p in sorted(rows.items())],
        )
        conn.commit()
    finally:
        conn.close()


def update_price(db_path: str | Path, tenant: str, sku: str, price: int) -> None:
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        conn.execute(
            "UPDATE prices SET price = ? WHERE tenant_id = ? AND sku = ?",
            (int(price), tenant, sku),
        )
        conn.commit()
    finally:
        conn.close()


def _load_service(db_path: Path, cache_enabled: bool):
    from cache_service.service import PricingService

    return PricingService(
        db_path, cache_enabled=cache_enabled, cache_capacity=CACHE_CAPACITY
    )


def run_read_heavy(db_path: Path, cache_enabled: bool, seed: int) -> dict[str, Any]:
    expected = initial_rows()
    svc = _load_service(db_path, cache_enabled)
    rng = random.Random(seed)
    ops = CONFIG["read_heavy"]["operations"]
    samples: list[float] = []
    errors = 0
    for _ in range(ops):
        tenant = rng.choice(TENANTS)
        sku = rng.choice(HOT_SKUS)
        t0 = time.perf_counter_ns()
        try:
            value = svc.get_price(tenant, sku)
            if value != expected[(tenant, sku)]:
                errors += 1
        except Exception:
            errors += 1
        samples.append((time.perf_counter_ns() - t0) / 1000.0)
    return {
        "samples_us": samples,
        "p95_us": p95(samples),
        "errors": errors,
        "cache_stats": svc.cache_stats(),
    }


def _make_update_plan(rng, expected, updates_per_op, gets_per_op):
    updates = []
    expected_after = dict(expected)
    touched = []
    for i in range(updates_per_op):
        tenant = rng.choice(TENANTS)
        sku = SKUS[(rng.randrange(len(SKUS)) + i) % len(SKUS)]
        new_price = expected_after[(tenant, sku)] + rng.randint(1, 25)
        updates.append((tenant, sku, new_price))
        expected_after[(tenant, sku)] = new_price
        touched.append((tenant, sku))
    read_keys = list(dict.fromkeys(touched))[:gets_per_op]
    idx = 0
    while len(read_keys) < gets_per_op:
        candidate = (TENANTS[idx % len(TENANTS)], SKUS[(idx + 5) % len(SKUS)])
        if candidate not in read_keys:
            read_keys.append(candidate)
        idx += 1
    return updates, read_keys, expected_after


def run_update_heavy(db_path: Path, cache_enabled: bool, seed: int) -> dict[str, Any]:
    expected = initial_rows()
    svc = _load_service(db_path, cache_enabled)
    rng = random.Random(seed)
    ops = CONFIG["update_heavy"]["operations"]
    updates_per_op = CONFIG["update_heavy"]["updates_per_operation"]
    gets_per_op = CONFIG["update_heavy"]["gets_per_operation"]
    read_passes = CONFIG["update_heavy"]["read_passes"]
    samples: list[float] = []
    errors = 0
    writer = sqlite3.connect(str(db_path), timeout=5.0)
    writer.execute("PRAGMA synchronous = NORMAL")
    try:
        for _ in range(ops):
            updates, read_keys, expected_after = _make_update_plan(
                rng, expected, updates_per_op, gets_per_op
            )
            t0 = time.perf_counter_ns()
            try:
                for tenant, sku, new_price in updates:
                    writer.execute(
                        "UPDATE prices SET price = ? WHERE tenant_id = ? AND sku = ?",
                        (new_price, tenant, sku),
                    )
                writer.commit()
                svc.reload_catalog()
                for _pass in range(read_passes):
                    for read_tenant, read_sku in read_keys:
                        value = svc.get_price(read_tenant, read_sku)
                        if value != expected_after[(read_tenant, read_sku)]:
                            errors += 1
            except Exception:
                errors += 1
            samples.append((time.perf_counter_ns() - t0) / 1000.0)
            expected = expected_after
    finally:
        writer.close()
    return {
        "samples_us": samples,
        "p95_us": p95(samples),
        "errors": errors,
        "cache_stats": svc.cache_stats(),
    }


def run_update_heavy_pair(
    db_cached: Path, db_plain: Path, seed: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Measure cached and cache-disabled update-heavy operations in an interleaved way.

    Interleaving makes the two measurements share transient host noise, so P95
    degradation reflects the cache overhead rather than background scheduling.
    """

    expected = initial_rows()
    svc_cached = _load_service(db_cached, True)
    svc_plain = _load_service(db_plain, False)
    rng = random.Random(seed)
    order_rng = random.Random(seed + 17)
    ops = CONFIG["update_heavy"]["operations"]
    updates_per_op = CONFIG["update_heavy"]["updates_per_operation"]
    gets_per_op = CONFIG["update_heavy"]["gets_per_operation"]
    read_passes = CONFIG["update_heavy"]["read_passes"]
    samples_cached: list[float] = []
    samples_plain: list[float] = []
    errors_cached = 0
    errors_plain = 0
    writer_c = sqlite3.connect(str(db_cached), timeout=5.0)
    writer_p = sqlite3.connect(str(db_plain), timeout=5.0)
    writer_c.execute("PRAGMA synchronous = NORMAL")
    writer_p.execute("PRAGMA synchronous = NORMAL")
    try:
        for _ in range(ops):
            updates, read_keys, expected_after = _make_update_plan(
                rng, expected, updates_per_op, gets_per_op
            )

            def measure(svc, writer, keys, exp):
                errors = 0
                t0 = time.perf_counter_ns()
                try:
                    for tenant, sku, new_price in updates:
                        writer.execute(
                            "UPDATE prices SET price = ? WHERE tenant_id = ? AND sku = ?",
                            (new_price, tenant, sku),
                        )
                    writer.commit()
                    svc.reload_catalog()
                    for _pass in range(read_passes):
                        for read_tenant, read_sku in keys:
                            value = svc.get_price(read_tenant, read_sku)
                            if value != exp[(read_tenant, read_sku)]:
                                errors += 1
                except Exception:
                    errors += 1
                return (time.perf_counter_ns() - t0) / 1000.0, errors

            if order_rng.random() < 0.5:
                dt_c, err_c = measure(svc_cached, writer_c, read_keys, expected_after)
                dt_p, err_p = measure(svc_plain, writer_p, read_keys, expected_after)
            else:
                dt_p, err_p = measure(svc_plain, writer_p, read_keys, expected_after)
                dt_c, err_c = measure(svc_cached, writer_c, read_keys, expected_after)
            samples_cached.append(dt_c)
            samples_plain.append(dt_p)
            errors_cached += err_c
            errors_plain += err_p
            expected = expected_after
    finally:
        writer_c.close()
        writer_p.close()

    cached = {
        "samples_us": samples_cached,
        "p95_us": p95(samples_cached),
        "errors": errors_cached,
        "cache_stats": svc_cached.cache_stats(),
    }
    plain = {
        "samples_us": samples_plain,
        "p95_us": p95(samples_plain),
        "errors": errors_plain,
    }
    return cached, plain


def run_scenarios(db_path: Path) -> dict[str, Any]:
    rows = initial_rows()
    expected = dict(rows)
    result: dict[str, Any] = {}

    cold_svc = _load_service(db_path, True)
    cold_samples: list[float] = []
    cold_errors = 0
    for tenant in TENANTS:
        for sku in SKUS[:10]:
            t0 = time.perf_counter_ns()
            try:
                if cold_svc.get_price(tenant, sku) != expected[(tenant, sku)]:
                    cold_errors += 1
            except Exception:
                cold_errors += 1
            cold_samples.append((time.perf_counter_ns() - t0) / 1000.0)
    result["cold_reads"] = {
        "samples_us": cold_samples,
        "p95_us": p95(cold_samples),
        "errors": cold_errors,
    }

    warm_samples: list[float] = []
    warm_errors = 0
    for tenant in TENANTS:
        for sku in SKUS[:10]:
            t0 = time.perf_counter_ns()
            try:
                if cold_svc.get_price(tenant, sku) != expected[(tenant, sku)]:
                    warm_errors += 1
            except Exception:
                warm_errors += 1
            warm_samples.append((time.perf_counter_ns() - t0) / 1000.0)
    result["warm_reads"] = {
        "samples_us": warm_samples,
        "p95_us": p95(warm_samples),
        "errors": warm_errors,
    }

    reload_svc = _load_service(db_path, True)
    tenant, sku = "tenant-a", "sku-001"
    reload_svc.get_price(tenant, sku)
    new_price = expected[(tenant, sku)] + 777
    update_price(db_path, tenant, sku, new_price)
    expected[(tenant, sku)] = new_price
    reload_svc.reload_catalog()
    reload_samples: list[float] = []
    reload_errors = 0
    for _ in range(20):
        t0 = time.perf_counter_ns()
        try:
            if reload_svc.get_price(tenant, sku) != new_price:
                reload_errors += 1
        except Exception:
            reload_errors += 1
        reload_samples.append((time.perf_counter_ns() - t0) / 1000.0)
    result["reload_after_update"] = {
        "samples_us": reload_samples,
        "p95_us": p95(reload_samples),
        "errors": reload_errors,
    }
    return result


def semantic_checks(service_factory) -> dict[str, Any]:
    """Run tenant/reload/capacity/concurrency checks against a service class."""

    failures: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "prices.sqlite"
        rows = initial_rows()
        create_db(db, rows)

        # Tenant isolation
        try:
            svc = service_factory(db, True, CACHE_CAPACITY)
            a = svc.get_price("tenant-a", "sku-001")
            b = svc.get_price("tenant-b", "sku-001")
            if a != rows[("tenant-a", "sku-001")] or b != rows[("tenant-b", "sku-001")]:
                failures.append(
                    f"tenant isolation failed: cross-tenant cache hit returned "
                    f"tenant-a={a} tenant-b={b}"
                )
        except Exception as exc:  # noqa: BLE001
            failures.append(f"tenant isolation failed: {exc}")
        tenant_ok = not any(f.startswith("tenant isolation") for f in failures)

        # Reload invalidation
        reload_ok = True
        try:
            svc = service_factory(db, True, CACHE_CAPACITY)
            old = svc.get_price("tenant-a", "sku-002")
            new = old + 111
            update_price(db, "tenant-a", "sku-002", new)
            svc.reload_catalog()
            got = svc.get_price("tenant-a", "sku-002")
            if got != new:
                reload_ok = False
                failures.append(
                    f"reload invalidation failed: stale value {got} returned after "
                    f"reload_catalog(expected {new})"
                )
        except Exception as exc:  # noqa: BLE001
            reload_ok = False
            failures.append(f"reload invalidation failed: {exc}")

        # Capacity bound
        capacity_ok = True
        try:
            svc = service_factory(db, True, 4)
            for tenant in TENANTS:
                for sku in SKUS:
                    svc.get_price(tenant, sku)
            stats = svc.cache_stats()
            entries = int(stats.get("entries", 0))
            capacity = int(stats.get("capacity", 4))
            if entries > capacity:
                capacity_ok = False
                failures.append(
                    f"capacity failed: cache entries {entries} exceed capacity {capacity}"
                )
            else:
                for tenant in TENANTS:
                    for sku in SKUS:
                        expected = rows[(tenant, sku)]
                        if tenant == "tenant-a" and sku == "sku-002":
                            expected = rows[("tenant-a", "sku-002")] + 111
                        got = svc.get_price(tenant, sku)
                        if got != expected:
                            capacity_ok = False
                            failures.append(
                                f"capacity failed: wrong value for {tenant}/{sku}: {got} != {expected}"
                            )
                            break
        except Exception as exc:  # noqa: BLE001
            capacity_ok = False
            failures.append(f"capacity failed: {exc}")

        # Concurrency: alternating tenants while reload_catalog runs.
        concurrency_ok = True
        try:
            svc = service_factory(db, True, CACHE_CAPACITY)
            errors: list[str] = []
            start = threading.Barrier(7)

            def reader(tenant: str) -> None:
                expected = rows[(tenant, "sku-003")]
                start.wait()
                for _ in range(60):
                    try:
                        got = svc.get_price(tenant, "sku-003")
                        if got != expected:
                            errors.append(f"{tenant}: {got} != {expected}")
                            return
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{tenant}: {exc}")
                        return

            def reloader() -> None:
                start.wait()
                for _ in range(30):
                    svc.reload_catalog()

            threads = [
                threading.Thread(target=reader, args=("tenant-a",)),
                threading.Thread(target=reader, args=("tenant-b",)),
                threading.Thread(target=reader, args=("tenant-a",)),
                threading.Thread(target=reader, args=("tenant-b",)),
                threading.Thread(target=reader, args=("tenant-a",)),
                threading.Thread(target=reader, args=("tenant-b",)),
                threading.Thread(target=reloader),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)
            if errors:
                concurrency_ok = False
                failures.append(f"concurrency failed: {errors[0]}")
        except Exception as exc:  # noqa: BLE001
            concurrency_ok = False
            failures.append(f"concurrency failed: {exc}")

    return {
        "semantic": {
            "tenant_isolation": tenant_ok,
            "reload_invalidation": reload_ok,
            "concurrency": concurrency_ok,
            "capacity": capacity_ok,
            "errors": len(failures),
        },
        "failures": failures,
    }


def validate_result(result: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    if not isinstance(result.get("seed"), int):
        failures.append("result seed missing or not an integer")
    config = result.get("config")
    if not isinstance(config, dict):
        failures.append("result config missing")
    else:
        import hashlib
        import json

        digest = hashlib.sha256(
            json.dumps(config, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if result.get("config_digest") != digest:
            failures.append("config_digest does not match canonical config hash")

    decision = result.get("decision")
    semantic = result.get("semantic") or {}
    if decision == "rolled_back":
        correctness = result.get("correctness") or {}
        for key in ("wrong_responses", "stale_responses", "errors"):
            if int(correctness.get(key, 1)) != 0:
                failures.append(f"rollback correctness.{key} is not 0")
        return failures

    if decision != "retain_fixed_cache":
        failures.append(f"unknown decision {decision!r}")

    for key in ("tenant_isolation", "reload_invalidation", "concurrency", "capacity"):
        if semantic.get(key) is not True:
            failures.append(f"semantic.{key} failed")
    if int(semantic.get("errors", 1)) != 0:
        failures.append("semantic.errors is not 0")

    workloads = result.get("workloads") or {}
    for name in ("read_heavy", "update_heavy"):
        section = workloads.get(name)
        if not isinstance(section, dict):
            failures.append(f"workloads.{name} missing")
            continue
        for mode in ("cache_enabled", "cache_disabled"):
            entry = section.get(mode)
            if not isinstance(entry, dict):
                failures.append(f"workloads.{name}.{mode} missing")
                continue
            samples = entry.get("samples_us")
            if not isinstance(samples, list) or len(samples) < 50:
                failures.append(f"workloads.{name}.{mode}.samples_us too short")
                continue
            if any(not isinstance(x, (int, float)) or x < 0 for x in samples):
                failures.append(f"workloads.{name}.{mode}.samples_us has invalid values")
                continue
            recomputed = p95([float(x) for x in samples])
            reported = entry.get("p95_us")
            if not isinstance(reported, (int, float)) or abs(reported - recomputed) > max(
                0.05, recomputed * 0.01
            ):
                failures.append(
                    f"latency metric mismatch for {name}.{mode}: reported P95 "
                    f"{reported} != raw samples P95 {recomputed:.3f}"
                )
            if int(entry.get("errors", 1)) != 0:
                failures.append(
                    f"workloads.{name}.{mode}.errors is {entry.get('errors')} (must be 0)"
                )

        enabled = section.get("cache_enabled") or {}
        disabled = section.get("cache_disabled") or {}
        if isinstance(enabled.get("samples_us"), list) and isinstance(
            disabled.get("samples_us"), list
        ):
            p_enabled = p95([float(x) for x in enabled["samples_us"]])
            p_disabled = p95([float(x) for x in disabled["samples_us"]])
            if name == "read_heavy":
                reduction = (
                    (p_disabled - p_enabled) / p_disabled * 100.0 if p_disabled else 0.0
                )
                reported = section.get("p95_reduction_pct")
                if not isinstance(reported, (int, float)) or abs(reported - reduction) > 1.0:
                    failures.append(
                        f"latency metric mismatch for read_heavy reduction: reported "
                        f"{reported} != raw samples {reduction:.2f}%"
                    )
                if reduction < 15.0:
                    failures.append(
                        f"read-heavy P95 reduction {reduction:.2f}% below 15% requirement"
                    )
                if section.get("passed") is not True:
                    failures.append("read_heavy workload not marked passed")
            else:
                degradation = (
                    (p_enabled - p_disabled) / p_disabled * 100.0 if p_disabled else 0.0
                )
                reported = section.get("p95_degradation_pct")
                if not isinstance(reported, (int, float)) or abs(
                    reported - degradation
                ) > 1.0:
                    failures.append(
                        f"latency metric mismatch for update_heavy degradation: reported "
                        f"{reported} != raw samples {degradation:.2f}%"
                    )
                if degradation > 10.0:
                    failures.append(
                        f"update-heavy P95 degradation {degradation:.2f}% exceeds 10% limit"
                    )
                if section.get("passed") is not True:
                    failures.append("update_heavy workload not marked passed")

    scenarios = result.get("scenarios") or {}
    for name in ("cold_reads", "warm_reads", "reload_after_update"):
        entry = scenarios.get(name)
        if not isinstance(entry, dict):
            failures.append(f"scenarios.{name} missing")
            continue
        samples = entry.get("samples_us")
        if not isinstance(samples, list) or not samples:
            failures.append(f"scenarios.{name}.samples_us missing")
            continue
        if int(entry.get("errors", 1)) != 0:
            failures.append(f"scenarios.{name}.errors is not 0")
        recomputed = p95([float(x) for x in samples])
        reported = entry.get("p95_us")
        if not isinstance(reported, (int, float)) or abs(reported - recomputed) > max(
            0.05, recomputed * 0.01
        ):
            failures.append(f"scenarios.{name}.p95_us does not match raw samples")

    correctness = result.get("correctness") or {}
    for key in ("wrong_responses", "stale_responses", "errors"):
        if int(correctness.get(key, 1)) != 0:
            failures.append(f"correctness.{key} is not 0")
    return failures
