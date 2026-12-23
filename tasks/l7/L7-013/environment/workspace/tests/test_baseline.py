import tempfile
import unittest
from pathlib import Path

from cache_service.db import create_database, set_price
from cache_service.service import PricingService


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = self.root / "prices.sqlite"
        create_database(
            self.db,
            [
                ("tenant-a", "sku-1", 1000),
                ("tenant-a", "sku-2", 2500),
            ],
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_single_tenant_reads_price_and_caches(self):
        svc = PricingService(self.db, cache_enabled=True, cache_capacity=8)
        self.assertEqual(svc.get_price("tenant-a", "sku-1"), 1000)
        self.assertEqual(svc.get_price("tenant-a", "sku-1"), 1000)
        stats = svc.cache_stats()
        self.assertTrue(stats["enabled"])
        self.assertEqual(stats["entries"], 1)

    def test_unknown_price_raises_keyerror(self):
        svc = PricingService(self.db, cache_enabled=True, cache_capacity=8)
        with self.assertRaises(KeyError):
            svc.get_price("tenant-a", "sku-missing")

    def test_cache_disabled_queries_database(self):
        svc = PricingService(self.db, cache_enabled=False)
        self.assertEqual(svc.get_price("tenant-a", "sku-2"), 2500)
        set_price(self.db, "tenant-a", "sku-2", 2600)
        self.assertEqual(svc.get_price("tenant-a", "sku-2"), 2600)
        self.assertEqual(svc.cache_stats()["entries"], 0)

    def test_reload_without_price_change_is_stable(self):
        svc = PricingService(self.db, cache_enabled=True, cache_capacity=8)
        self.assertEqual(svc.get_price("tenant-a", "sku-1"), 1000)
        svc.reload_catalog()
        self.assertEqual(svc.get_price("tenant-a", "sku-1"), 1000)

    def test_seed_database_helper(self):
        seed_db = self.root / "from-seed.sqlite"
        seed_path = Path(__file__).resolve().parent.parent / "data" / "catalog_seed.json"
        from cache_service.db import create_database_from_seed

        create_database_from_seed(seed_db, seed_path)
        svc = PricingService(seed_db, cache_enabled=False)
        self.assertGreater(svc.get_price("tenant-a", "sku-001"), 0)


if __name__ == "__main__":
    unittest.main()
