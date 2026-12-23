import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from catalogd.loader import load_catalog
from catalogd.server import create_server
from catalogd.service import CatalogService


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog_doc = load_catalog(ROOT / "data" / "catalog.json")
        cls.first_sku = sorted(cls.catalog_doc["items"])[0]
        cls.service = CatalogService(ROOT / "data" / "catalog.json")
        cls.server = create_server(cls.service, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        self.conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)

    def tearDown(self):
        self.conn.close()

    def get(self, path):
        self.conn.request("GET", path)
        response = self.conn.getresponse()
        body = response.read()
        return response.status, json.loads(body.decode("utf-8"))

    def test_health(self):
        status, payload = self.get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"status": "ok"})

    def test_price_and_stock_schema(self):
        item = self.catalog_doc["items"][self.first_sku]
        status, price = self.get(f"/price?sku={self.first_sku}")
        self.assertEqual(status, 200)
        self.assertEqual(set(price.keys()), {"sku", "price", "currency", "updated_at"})
        self.assertEqual(price["sku"], self.first_sku)
        self.assertEqual(price["price"], item["price"])
        self.assertEqual(price["currency"], item["currency"])
        status, stock = self.get(f"/stock?sku={self.first_sku}")
        self.assertEqual(status, 200)
        self.assertEqual(set(stock.keys()), {"sku", "stock", "updated_at"})
        self.assertEqual(stock["stock"], item["stock"])

    def test_error_responses(self):
        status, payload = self.get("/price?sku=missing-sku")
        self.assertEqual(status, 404)
        self.assertEqual(payload.get("error"), "not_found")
        status, payload = self.get("/price")
        self.assertEqual(status, 400)
        self.assertEqual(payload.get("error"), "missing_sku")
        status, payload = self.get("/unknown")
        self.assertEqual(status, 404)
        self.assertEqual(payload.get("error"), "unknown_path")

    def test_stats_and_repeat_queries(self):
        status, stats_before = self.get("/stats")
        self.assertEqual(status, 200)
        for key in ("entries", "hits", "misses", "hit_rate", "data_version", "reloads"):
            self.assertIn(key, stats_before)
        first = self.get(f"/price?sku={self.first_sku}")
        second = self.get(f"/price?sku={self.first_sku}")
        self.assertEqual(first, second)
        status, stats_after = self.get("/stats")
        self.assertEqual(status, 200)
        self.assertGreater(stats_after["hits"], stats_before["hits"])


if __name__ == "__main__":
    unittest.main()
