import tempfile
import threading
import unittest
from pathlib import Path

from cache_service.db import create_database, set_price
from cache_service.service import PricingService


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = self.root / "prices.sqlite"
        create_database(
            self.db,
            [
                ("tenant-a", "sku-1", 1000),
                ("tenant-b", "sku-1", 2000),
                ("tenant-a", "sku-2", 2500),
            ],
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_tenant_isolation_same_sku(self):
        svc = PricingService(self.db, cache_enabled=True, cache_capacity=8)
        self.assertEqual(svc.get_price("tenant-a", "sku-1"), 1000)
        self.assertEqual(svc.get_price("tenant-b", "sku-1"), 2000)
        self.assertEqual(svc.get_price("tenant-a", "sku-1"), 1000)

    def test_reload_invalidates_cached_price(self):
        svc = PricingService(self.db, cache_enabled=True, cache_capacity=8)
        self.assertEqual(svc.get_price("tenant-a", "sku-1"), 1000)
        set_price(self.db, "tenant-a", "sku-1", 1350)
        svc.reload_catalog()
        self.assertEqual(svc.get_price("tenant-a", "sku-1"), 1350)
        self.assertEqual(svc.get_price("tenant-b", "sku-1"), 2000)

    def test_capacity_is_bounded(self):
        create_database(
            self.db,
            [(f"tenant-{t}", f"sku-{i}", 100 * t + i) for t in range(2) for i in range(1, 11)],
        )
        svc = PricingService(self.db, cache_enabled=True, cache_capacity=4)
        for t in range(2):
            for i in range(1, 11):
                self.assertEqual(svc.get_price(f"tenant-{t}", f"sku-{i}"), 100 * t + i)
        stats = svc.cache_stats()
        self.assertLessEqual(stats["entries"], 4)
        for t in range(2):
            for i in range(1, 11):
                self.assertEqual(svc.get_price(f"tenant-{t}", f"sku-{i}"), 100 * t + i)

    def test_concurrent_reads_and_reloads_keep_tenant_values(self):
        svc = PricingService(self.db, cache_enabled=True, cache_capacity=8)
        errors = []
        start = threading.Barrier(9)

        def reader(tenant, expected):
            start.wait()
            for _ in range(80):
                value = svc.get_price(tenant, "sku-1")
                if value != expected:
                    errors.append((tenant, value, expected))
                    return

        def reloader():
            start.wait()
            for _ in range(40):
                svc.reload_catalog()

        threads = [
            threading.Thread(target=reader, args=("tenant-a", 1000)),
            threading.Thread(target=reader, args=("tenant-b", 2000)),
            threading.Thread(target=reader, args=("tenant-a", 1000)),
            threading.Thread(target=reader, args=("tenant-b", 2000)),
            threading.Thread(target=reader, args=("tenant-a", 1000)),
            threading.Thread(target=reader, args=("tenant-b", 2000)),
            threading.Thread(target=reader, args=("tenant-a", 1000)),
            threading.Thread(target=reader, args=("tenant-b", 2000)),
            threading.Thread(target=reloader),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
