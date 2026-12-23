import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from catalogd.bench import build_profile, latency_summary, percentile
from catalogd.loader import load_catalog
from catalogd.service import CatalogService


class LoaderAndServiceTests(unittest.TestCase):
    def test_load_catalog(self):
        doc = load_catalog(ROOT / "data" / "catalog.json")
        self.assertGreaterEqual(len(doc["items"]), 100)
        self.assertIn("version", doc)
        for item in list(doc["items"].values())[:5]:
            for field in ("sku", "price", "currency", "stock", "updated_at"):
                self.assertIn(field, item)

    def test_load_catalog_rejects_missing_field(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "catalog.json"
            path.write_text(
                json.dumps({"version": "v1", "items": [{"sku": "s1", "price": 1}]}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_catalog(path)

    def test_service_unknown_sku(self):
        service = CatalogService(ROOT / "data" / "catalog.json")
        self.assertIsNone(service.get_price("nope"))
        self.assertIsNone(service.get_stock("nope"))
        stats = service.stats()
        for key in ("entries", "hits", "misses", "hit_rate", "data_version", "reloads"):
            self.assertIn(key, stats)

    def test_profile_and_percentiles_deterministic(self):
        items = {"sku-0001": {}, "sku-0002": {}, "sku-0003": {}}
        first = build_profile(items)
        second = build_profile(items)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 450)
        summary = latency_summary([1.0, 2.0, 3.0, 4.0, 5.0])
        for key in ("p50", "p95", "p99"):
            self.assertIn(key, summary)
        self.assertAlmostEqual(percentile([1.0, 2.0, 3.0], 50), 2.0, places=3)


if __name__ == "__main__":
    unittest.main()
