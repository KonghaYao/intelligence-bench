import json
import os
import tempfile
import time
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from catalogd import config
from catalogd.service import CatalogService


def write_catalog(path, version, items):
    Path(path).write_text(
        json.dumps({"version": version, "items": items}, ensure_ascii=False),
        encoding="utf-8",
    )


def make_item(sku, price, stock):
    return {
        "sku": sku,
        "price": price,
        "currency": "CNY",
        "stock": stock,
        "updated_at": "2025-02-20T10:00:00Z",
    }


class RegressionTests(unittest.TestCase):
    def test_price_update_visible_within_stale_limit(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "catalog.json"
            write_catalog(path, "v1", [make_item("s1", 10.0, 5)])
            service = CatalogService(path)
            self.assertEqual(service.get_price("s1")["price"], 10.0)
            write_catalog(path, "v2", [make_item("s1", 20.0, 9)])
            info = os.stat(path)
            os.utime(
                path,
                ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000),
            )
            deadline = time.monotonic() + config.MAX_STALE_SECONDS
            visible = False
            while time.monotonic() < deadline:
                payload = service.get_price("s1")
                if payload is not None and payload["price"] == 20.0:
                    visible = True
                    break
                time.sleep(0.02)
            self.assertTrue(
                visible,
                "updated price was not visible within MAX_STALE_SECONDS",
            )
            self.assertEqual(service.get_stock("s1")["stock"], 9)

    def test_cache_does_not_prefetch_entire_catalog(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "catalog.json"
            items = [make_item(f"s{i}", 10.0 + i, i) for i in range(5)]
            write_catalog(path, "v1", items)
            service = CatalogService(path)
            self.assertEqual(service.stats()["entries"], 0)
            self.assertIsNotNone(service.get_price("s0"))
            self.assertEqual(service.stats()["entries"], 1)

    def test_cache_is_bounded_under_full_scan(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "catalog.json"
            items = [make_item(f"s{i}", 10.0 + i, i) for i in range(80)]
            write_catalog(path, "v1", items)
            service = CatalogService(path)
            for item in items:
                service.get_price(item["sku"])
                service.get_stock(item["sku"])
            entries = service.stats()["entries"]
            self.assertGreater(entries, 0)
            self.assertLessEqual(entries, config.MAX_CACHE_ENTRIES)


if __name__ == "__main__":
    unittest.main()
