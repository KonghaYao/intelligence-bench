from __future__ import annotations

import time

from . import config
from .cache import CatalogCache
from .loader import load_catalog


class CatalogService:
    def __init__(self, data_path):
        self.data_path = str(data_path)
        self.cache = CatalogCache(config.CACHE_TTL_SECONDS)
        self.catalog = {}
        self.version = "unknown"
        self.reload_count = 0
        self._last_reload = 0.0
        self._load(prefetch=config.PREFETCH_ALL, now=time.monotonic())

    def _load(self, prefetch, now):
        doc = load_catalog(self.data_path)
        self.catalog = doc["items"]
        self.version = doc["version"]
        self._last_reload = now
        self.reload_count += 1
        if prefetch:
            for sku in sorted(self.catalog):
                record = self.catalog[sku]
                self.cache.set(("price", sku), record, now=now)
                self.cache.set(("stock", sku), record, now=now)

    def _maybe_reload(self):
        now = time.monotonic()
        if now - self._last_reload >= config.RELOAD_INTERVAL_SECONDS:
            self.cache.clear()
            self._load(prefetch=config.PREFETCH_ALL, now=now)

    def _get_record(self, sku, kind):
        self._maybe_reload()
        if sku not in self.catalog:
            return None
        key = (kind, sku)
        record = self.cache.get(key)
        if record is None:
            record = self.catalog[sku]
            self.cache.set(key, record)
        return record

    def get_price(self, sku):
        record = self._get_record(sku, "price")
        if record is None:
            return None
        return {
            "sku": record["sku"],
            "price": record["price"],
            "currency": record["currency"],
            "updated_at": record["updated_at"],
        }

    def get_stock(self, sku):
        record = self._get_record(sku, "stock")
        if record is None:
            return None
        return {
            "sku": record["sku"],
            "stock": record["stock"],
            "updated_at": record["updated_at"],
        }

    def stats(self):
        stats = self.cache.stats()
        stats["data_version"] = self.version
        stats["reloads"] = self.reload_count
        return stats
