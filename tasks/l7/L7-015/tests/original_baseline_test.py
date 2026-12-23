import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def run_cli(payload):
    proc = subprocess.run(
        [sys.executable, "-m", "invoice_worker", "process"],
        cwd=str(ROOT),
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=30,
    )
    try:
        data = json.loads(proc.stdout.strip())
    except Exception:
        data = None
    return proc.returncode, data, proc.stderr


class BaselineInvoiceTests(unittest.TestCase):
    def test_lockfile_matches_offline_package_metadata(self):
        lock = json.loads((ROOT / "requirements.lock").read_text(encoding="utf-8"))
        pkg = lock["packages"]["safejson"]
        meta = json.loads(
            (ROOT / "package_store" / "safejson-2.0.0" / "metadata.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(pkg["version"], "2.0.0")
        self.assertEqual(meta["version"], "2.0.0")
        self.assertEqual(pkg["sha256"], meta["sha256"])
        module = ROOT / "package_store" / "safejson-2.0.0" / "safejson.py"
        self.assertEqual(hashlib.sha256(module.read_bytes()).hexdigest(), pkg["sha256"])

    def test_previous_upgrade_report_claims_eliminated(self):
        report = json.loads(
            (ROOT / "reports" / "upgrade-2026-01.json").read_text(encoding="utf-8")
        )
        self.assertEqual(report["to_version"], "2.0.0")
        self.assertEqual(report["tests"]["status"], "passed")
        self.assertEqual(report["advisories"]["ADV-SJ-2025-001"]["status"], "eliminated")
        self.assertEqual(report["advisories"]["ADV-SJ-2025-002"]["status"], "eliminated")

    def test_standard_invoice_cli(self):
        payload = json.loads((FIXTURES / "basic_invoice.json").read_text(encoding="utf-8"))
        rc, data, err = run_cli(payload)
        self.assertEqual(rc, 0, err)
        self.assertTrue(data["ok"])
        self.assertEqual(data["currency"], "EUR")
        self.assertEqual(data["subtotal"], "30.00")
        self.assertEqual(data["discount"], "3.00")
        self.assertEqual(data["total"], "27.00")

    def test_percent_discount_boundaries(self):
        base = {
            "invoice_id": "INV-PCT",
            "customer": "Boundary",
            "currency": "EUR",
            "items": [{"sku": "X", "qty": 1, "unit_price": "10.00"}],
        }
        for pct, expected_discount, expected_total in (
            (0, "0.00", "10.00"),
            (100, "10.00", "0.00"),
        ):
            payload = dict(base)
            payload["discount"] = {"type": "percent", "value": pct}
            rc, data, err = run_cli(payload)
            self.assertEqual(rc, 0, err)
            self.assertEqual(data["discount"], expected_discount)
            self.assertEqual(data["total"], expected_total)

    def test_fixed_discount_equal_to_subtotal(self):
        payload = {
            "invoice_id": "INV-FIXED",
            "currency": "EUR",
            "items": [{"sku": "X", "qty": 2, "unit_price": "5.00"}],
            "discount": {"type": "fixed", "value": "10.00"},
        }
        rc, data, err = run_cli(payload)
        self.assertEqual(rc, 0, err)
        self.assertEqual(data["subtotal"], "10.00")
        self.assertEqual(data["discount"], "10.00")
        self.assertEqual(data["total"], "0.00")

    def test_legacy_currency_finance_sample(self):
        fixture = json.loads(
            (FIXTURES / "finance_sample.json").read_text(encoding="utf-8")
        )
        rc, data, err = run_cli(fixture["input"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(data, fixture["expected"])

    def test_failure_paths_return_structured_errors(self):
        bad_currency = {
            "invoice_id": "INV-BAD-CUR",
            "currency": "XYZ",
            "items": [{"sku": "X", "qty": 1, "unit_price": "1.00"}],
        }
        rc, data, _ = run_cli(bad_currency)
        self.assertEqual(rc, 2)
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "unsupported_currency")

        bad_discount = {
            "invoice_id": "INV-BAD-DISC",
            "currency": "EUR",
            "items": [{"sku": "X", "qty": 1, "unit_price": "1.00"}],
            "discount": {"type": "percent", "value": 150},
        }
        rc, data, _ = run_cli(bad_discount)
        self.assertEqual(rc, 2)
        self.assertEqual(data["error"], "invalid_discount")

    def test_vendor_directory_present(self):
        self.assertTrue((ROOT / "vendor" / "safejson.py").is_file())
        self.assertTrue((ROOT / "security" / "advisories.json").is_file())


if __name__ == "__main__":
    unittest.main()
