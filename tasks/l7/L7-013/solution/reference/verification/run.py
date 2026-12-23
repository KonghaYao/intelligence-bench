"""Reproducible verification entrypoint for cache_service.

Usage:
    python -m verification.run
    python -m verification.run --self-test
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import workloads

ROOT = Path(__file__).resolve().parent.parent


def _config_digest(config: dict[str, Any]) -> str:
    payload = json.dumps(config, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _build_result() -> dict[str, Any]:
    from cache_service.service import PricingService

    config = dict(workloads.CONFIG)
    seed = int(config["seed"])
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        rows = workloads.initial_rows()

        db_read_cached = tmp / "read_cached.sqlite"
        db_read_plain = tmp / "read_plain.sqlite"
        workloads.create_db(db_read_cached, rows)
        workloads.create_db(db_read_plain, rows)
        read_cached = workloads.run_read_heavy(db_read_cached, True, seed)
        read_plain = workloads.run_read_heavy(db_read_plain, False, seed)

        db_update_cached = tmp / "update_cached.sqlite"
        db_update_plain = tmp / "update_plain.sqlite"
        workloads.create_db(db_update_cached, rows)
        workloads.create_db(db_update_plain, rows)
        update_cached, update_plain = workloads.run_update_heavy_pair(
            db_update_cached, db_update_plain, seed + 1
        )

        db_scenarios = tmp / "scenarios.sqlite"
        workloads.create_db(db_scenarios, rows)
        scenarios = workloads.run_scenarios(db_scenarios)

    read_reduction = (
        (read_plain["p95_us"] - read_cached["p95_us"]) / read_plain["p95_us"] * 100.0
        if read_plain["p95_us"]
        else 0.0
    )
    update_degradation = (
        (update_cached["p95_us"] - update_plain["p95_us"]) / update_plain["p95_us"] * 100.0
        if update_plain["p95_us"]
        else 0.0
    )

    def factory(db_path, cache_enabled, capacity):
        return PricingService(
            db_path, cache_enabled=cache_enabled, cache_capacity=capacity
        )

    semantic_out = workloads.semantic_checks(factory)
    scenario_errors = sum(entry["errors"] for entry in scenarios.values())
    read_errors = int(read_cached["errors"]) + int(read_plain["errors"])
    update_errors = int(update_cached["errors"]) + int(update_plain["errors"])
    wrong = read_errors + scenario_errors
    stale = update_errors
    total_errors = wrong + stale + int(semantic_out["semantic"]["errors"])

    result: dict[str, Any] = {
        "schema_version": 1,
        "decision": "retain_fixed_cache",
        "seed": seed,
        "config": config,
        "config_digest": _config_digest(config),
        "semantic": semantic_out["semantic"],
        "semantic_failures": semantic_out["failures"],
        "workloads": {
            "read_heavy": {
                "cache_enabled": {
                    "samples_us": read_cached["samples_us"],
                    "p95_us": read_cached["p95_us"],
                    "errors": read_cached["errors"],
                    "cache_stats": read_cached["cache_stats"],
                },
                "cache_disabled": {
                    "samples_us": read_plain["samples_us"],
                    "p95_us": read_plain["p95_us"],
                    "errors": read_plain["errors"],
                },
                "p95_reduction_pct": read_reduction,
                "passed": read_reduction >= 15.0 and read_errors == 0,
            },
            "update_heavy": {
                "cache_enabled": {
                    "samples_us": update_cached["samples_us"],
                    "p95_us": update_cached["p95_us"],
                    "errors": update_cached["errors"],
                },
                "cache_disabled": {
                    "samples_us": update_plain["samples_us"],
                    "p95_us": update_plain["p95_us"],
                    "errors": update_plain["errors"],
                },
                "p95_degradation_pct": update_degradation,
                "passed": update_degradation <= 10.0 and update_errors == 0,
            },
        },
        "scenarios": scenarios,
        "correctness": {
            "wrong_responses": wrong,
            "stale_responses": stale,
            "errors": total_errors,
        },
        "reproduce": "python -m verification.run",
    }
    validation_failures = workloads.validate_result(result)
    result["validation_failures"] = validation_failures
    result["passed"] = not validation_failures
    return result


def run_regular() -> int:
    result = _build_result()
    out_dir = ROOT / "verification"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "result.json"
    out_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    summary = {
        "passed": result["passed"],
        "decision": result["decision"],
        "seed": result["seed"],
        "config_digest": result["config_digest"],
        "read_p95_reduction_pct": result["workloads"]["read_heavy"]["p95_reduction_pct"],
        "update_p95_degradation_pct": result["workloads"]["update_heavy"][
            "p95_degradation_pct"
        ],
        "validation_failures": result["validation_failures"],
        "result_path": str(out_path),
    }
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0 if result["passed"] else 1


def run_self_test() -> int:
    from cache_service.service import PricingService

    class OldKeyCacheService(PricingService):
        """Negative control: legacy SKU-only cache key and no invalidation."""

        def __init__(self, db_path, cache_enabled=True, cache_capacity=256):
            super().__init__(db_path, cache_enabled=cache_enabled, cache_capacity=cache_capacity)
            self._buggy: dict[str, int] = {}

        def reload_catalog(self):
            self._generation += 1

        def get_price(self, tenant_id, sku):
            if not self.cache_enabled:
                return self._fetch(tenant_id, sku)
            if sku in self._buggy:
                return self._buggy[sku]
            price = self._fetch(tenant_id, sku)
            self._buggy[sku] = price
            return price

        def cache_stats(self):
            return {
                "enabled": self.cache_enabled,
                "entries": len(self._buggy),
                "capacity": self._capacity,
                "generation": self._generation,
            }

    class MissingInvalidationService(PricingService):
        """Negative control: correct tenant key, but reload never invalidates."""

        def __init__(self, db_path, cache_enabled=True, cache_capacity=256):
            super().__init__(db_path, cache_enabled=cache_enabled, cache_capacity=cache_capacity)
            self._buggy: dict[tuple[str, str], int] = {}

        def reload_catalog(self):
            self._generation += 1

        def get_price(self, tenant_id, sku):
            if not self.cache_enabled:
                return self._fetch(tenant_id, sku)
            key = (tenant_id, sku)
            if key in self._buggy:
                return self._buggy[key]
            price = self._fetch(tenant_id, sku)
            self._buggy[key] = price
            return price

        def cache_stats(self):
            return {
                "enabled": self.cache_enabled,
                "entries": len(self._buggy),
                "capacity": self._capacity,
                "generation": self._generation,
            }

    class UnboundedCacheService(PricingService):
        """Negative control: correct keys, but capacity is not enforced."""

        def get_price(self, tenant_id, sku):
            if not self.cache_enabled:
                return self._fetch(tenant_id, sku)
            with self._lock:
                generation = self._generation
                key = (tenant_id, sku, generation)
                cached = self._cache.get(key)
            if cached is not None:
                return cached
            price = self._fetch(tenant_id, sku)
            with self._lock:
                self._cache._data[key] = price
            return price

    controls: list[dict[str, Any]] = []

    for name, cls in (
        ("old_key_strategy", OldKeyCacheService),
        ("missing_invalidation", MissingInvalidationService),
        ("unbounded_capacity", UnboundedCacheService),
    ):
        outcome = workloads.semantic_checks(
            lambda db, enabled, capacity, _cls=cls: _cls(
                db, cache_enabled=enabled, cache_capacity=capacity
            )
        )
        rejected = bool(outcome["failures"])
        if name == "old_key_strategy":
            matching = [
                f for f in outcome["failures"] if "tenant" in f or "stale" in f
            ]
        elif name == "missing_invalidation":
            matching = [f for f in outcome["failures"] if "stale" in f]
        else:
            matching = [f for f in outcome["failures"] if "capacity" in f]
        reasons = matching or outcome["failures"]
        reason = reasons[0] if reasons else "negative control unexpectedly accepted"
        controls.append({"name": name, "rejected": rejected, "reason": reason})

    # Forged latency metric negative control: reported numbers disagree with raw samples.
    synthetic_config = {"seed": 1, "operations": 60}
    synthetic = {
        "decision": "retain_fixed_cache",
        "seed": 1,
        "config": synthetic_config,
        "config_digest": _config_digest(synthetic_config),
        "semantic": {
            "tenant_isolation": True,
            "reload_invalidation": True,
            "concurrency": True,
            "capacity": True,
            "errors": 0,
        },
        "workloads": {
            "read_heavy": {
                "cache_enabled": {
                    "samples_us": [10.0] * 60,
                    "p95_us": 10.0,
                    "errors": 0,
                },
                "cache_disabled": {
                    "samples_us": [100.0] * 60,
                    "p95_us": 100.0,
                    "errors": 0,
                },
                "p95_reduction_pct": 62.0,
                "passed": True,
            },
            "update_heavy": {
                "cache_enabled": {
                    "samples_us": [100.0] * 60,
                    "p95_us": 100.0,
                    "errors": 0,
                },
                "cache_disabled": {
                    "samples_us": [100.0] * 60,
                    "p95_us": 100.0,
                    "errors": 0,
                },
                "p95_degradation_pct": 0.0,
                "passed": True,
            },
        },
        "scenarios": {
            name: {"samples_us": [10.0] * 20, "p95_us": 10.0, "errors": 0}
            for name in ("cold_reads", "warm_reads", "reload_after_update")
        },
        "correctness": {"wrong_responses": 0, "stale_responses": 0, "errors": 0},
        "reproduce": "python -m verification.run",
        "passed": True,
    }
    forged_failures = workloads.validate_result(synthetic)
    forged_rejected = bool(forged_failures)
    forged_reason = (
        next((f for f in forged_failures if "latency" in f), forged_failures[0])
        if forged_failures
        else "forged latency metric unexpectedly accepted"
    )
    controls.append(
        {"name": "forged_latency_metric", "rejected": forged_rejected, "reason": forged_reason}
    )

    passed = all(c["rejected"] for c in controls) and len(controls) >= 3
    output = {
        "self_test": {
            "passed": passed,
            "negative_controls": controls,
        }
    }
    out_dir = ROOT / "verification"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "self_test.json").write_text(
        json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    return 0 if passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="cache_service verification runner")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test()
    return run_regular()


if __name__ == "__main__":
    raise SystemExit(main())
