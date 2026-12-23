"""PricingService public API."""

from __future__ import annotations

import os
import sqlite3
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
        self._capacity = int(cache_capacity)
        self._cache = PriceCache(capacity=self._capacity)
        self._catalog_version = 0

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
        # The optimized path bumped an internal generation counter but did not
        # invalidate entries cached under the old catalog version.
        self._catalog_version += 1

    def get_price(self, tenant_id: str, sku: str) -> int:
        if self.cache_enabled:
            cached = self._cache.get(sku)
            if cached is not None:
                return cached
        price = self._fetch(tenant_id, sku)
        if self.cache_enabled:
            self._cache.set(sku, price)
        return price

    def cache_stats(self) -> dict[str, int | bool]:
        return {
            "enabled": self.cache_enabled,
            "entries": self._cache.entries() if self.cache_enabled else 0,
            "capacity": self._capacity if self.cache_enabled else 0,
            "generation": self._catalog_version,
        }
