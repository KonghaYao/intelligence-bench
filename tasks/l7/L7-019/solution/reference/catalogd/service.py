from __future__ import annotations

import json
import os

from . import config
from .cache import CatalogCache
from .loader import load_catalog


class CatalogService:
    def __init__(self, data_path):
        self.data_path = str(data_path)
        self.cache = CatalogCache(
            config.CACHE_TTL_SECONDS, max_entries=config.MAX_CACHE_ENTRIES
        )
        self.catalog = {}
        self.version = "unknown"
        self.reload_count = 0
        self._stat_token = None
        self._load(prefetch=config.PREFETCH_ALL)

    def _current_stat_token(self):
        info = os.stat(self.data_path)
        return (info.st_mtime_ns, info.st_size, info.st_ino)

    def _load(self, prefetch=False):
        doc = load_catalog(self.data_path)
        self.catalog = doc["items"]
        self.version = doc["version"]
        self._stat_token = self._current_stat_token()
        self.reload_count += 1
        if prefetch:
            for sku in sorted(self.catalog):
                record = self.catalog[sku]
                self._build_entry("price", record)

    def _ensure_fresh(self):
        current = self._current_stat_token()
        if current == self._stat_token:
            return
        self.cache.clear()
        doc = load_catalog(self.data_path)
        self.catalog = doc["items"]
        self.version = doc["version"]
        self._stat_token = current
        self.reload_count += 1

    @staticmethod
    def _build_payload(kind, record):
        if kind == "price":
            payload = {
                "sku": record["sku"],
                "price": record["price"],
                "currency": record["currency"],
                "updated_at": record["updated_at"],
            }
        else:
            payload = {
                "sku": record["sku"],
                "stock": record["stock"],
                "updated_at": record["updated_at"],
            }
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return payload, body

    def _build_entry(self, kind, record):
        payload, body = self._build_payload(kind, record)
        self.cache.set((kind, str(record["sku"])), payload, body)
        return payload, body

    def _lookup(self, kind, sku):
        self._ensure_fresh()
        record = self.catalog.get(sku)
        if record is None:
            return None, None
        key = (kind, sku)
        entry = self.cache.get(key)
        if entry is not None:
            return entry.payload, entry.body
        payload, body = self._build_entry(kind, record)
        return payload, body

    def get_price(self, sku):
        payload, _ = self._lookup("price", sku)
        return dict(payload) if payload is not None else None

    def get_stock(self, sku):
        payload, _ = self._lookup("stock", sku)
        return dict(payload) if payload is not None else None

    def get_price_body(self, sku):
        _, body = self._lookup("price", sku)
        return body

    def get_stock_body(self, sku):
        _, body = self._lookup("stock", sku)
        return body

    def stats(self):
        stats = self.cache.stats()
        stats["data_version"] = self.version
        stats["reloads"] = self.reload_count
        return stats
