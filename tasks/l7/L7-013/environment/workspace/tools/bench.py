#!/usr/bin/env python3
"""Legacy benchmark used for reports/optimization-2026-03.md.

It only measures one tenant against a warm cache and never exercises reloads,
multi-tenant lookups, wrong results, or cache capacity.
"""

from __future__ import annotations

import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cache_service.db import create_database_from_seed  # noqa: E402
from cache_service.service import PricingService  # noqa: E402


def p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    idx = max(0, int((0.95 * len(ordered) + 0.999999)) - 1)
    return ordered[min(idx, len(ordered) - 1)]


def main() -> int:
    rng = random.Random(20260301)
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "prices.sqlite"
        create_database_from_seed(db, ROOT / "data" / "catalog_seed.json")
        svc = PricingService(db, cache_enabled=True, cache_capacity=256)
        keys = [f"sku-{i:03d}" for i in range(1, 13)]
        # Warm the cache for a single tenant before measuring.
        for sku in keys:
            svc.get_price("tenant-a", sku)
        samples = []
        for _ in range(200):
            sku = rng.choice(keys)
            t0 = time.perf_counter_ns()
            svc.get_price("tenant-a", sku)
            samples.append((time.perf_counter_ns() - t0) / 1000.0)
        print(
            f"single-tenant warm-cache p95={p95(samples):.3f}us "
            f"median={statistics.median(samples):.3f}us samples={len(samples)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
