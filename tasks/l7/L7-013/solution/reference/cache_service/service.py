"""PricingService with corrected tenant/version-isolated cache."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path

from .cache import PriceCache


class PricingService:
    def __init__(
        self,
        db_path: str | Path,
        cache_enabled: bool | None = None,
        cache_capacity: int = 256,
    ) -> None:
        self.db_path = str(db_path)
        if cache_enabled is None:
            cache_enabled = os.environ.get("CACHE_SERVICE_DISABLE_CACHE") != "1"
        self.cache_enabled = bool(cache_enabled)
        self._capacity = max(1, int(cache_capacity))
        self._cache = PriceCache(capacity=self._capacity)
        self._lock = threading.RLock()
        self._generation = 0

    def _fetch(self, tenant_id: str, sku: str) -> int:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT price FROM prices WHERE tenant_id = ? AND sku = ?",
                (tenant_id, sku),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise KeyError(f"unknown price for tenant={tenant_id!r} sku={sku!r}")
        return int(row[0])

    def reload_catalog(self) -> None:
        # Advance the generation and drop all entries from older generations.
        with self._lock:
            self._generation += 1
            self._cache.clear()

    def get_price(self, tenant_id: str, sku: str) -> int:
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
            if generation == self._generation:
                self._cache.set(key, price)
        return price

    def cache_stats(self) -> dict[str, int | bool]:
        with self._lock:
            entries = self._cache.entries() if self.cache_enabled else 0
            return {
                "enabled": self.cache_enabled,
                "entries": entries,
                "capacity": self._capacity if self.cache_enabled else 0,
                "generation": self._generation,
            }
