import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ledger_import.importer import import_batch
from ledger_import.validation import parse_batch

ROOT = Path(__file__).resolve().parent.parent


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = self.root / "ledger.sqlite"

    def tearDown(self):
        self._tmp.cleanup()

    def test_parse_batch_csv_and_json(self):
        parsed = parse_batch(ROOT / "batches" / "batch-001")
        self.assertIsNone(parsed["fatal"])
        self.assertEqual(len(parsed["rows"]), 5)
        self.assertEqual({f["path"] for f in parsed["files"]}, {"transactions.csv", "payments.json"})

    def test_import_csv_json_values_and_counts(self):
        report_path = self.root / "report.json"
        report, ok = import_batch(ROOT / "batches" / "batch-001", self.db, report_path)
        self.assertTrue(ok)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["input"], 5)
        self.assertEqual(report["imported"], 5)
        self.assertEqual(report["duplicate_skipped"], 0)
        self.assertEqual(report["rejected"], 0)
        self.assertEqual(
            report["input"],
            report["imported"] + report["duplicate_skipped"] + report["rejected"],
        )
        self.assertTrue(report_path.is_file())
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(
                "SELECT account, amount, currency, occurred_at, description "
                "FROM transactions ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        self.assertIn(
            ("acct-1001", "1250.50", "CNY", "2026-02-01T09:30:00+08:00", "office supplies"),
            rows,
        )
        self.assertIn(
            ("acct-2002", "88.00", "USD", "2026-02-02T14:15:30-05:00", "subscription"),
            rows,
        )

    def test_reimport_same_batch_is_idempotent(self):
        _, ok = import_batch(ROOT / "batches" / "batch-001", self.db)
        self.assertTrue(ok)
        report, ok = import_batch(ROOT / "batches" / "batch-001", self.db)
        self.assertTrue(ok)
        self.assertEqual(report["input"], 5)
        self.assertEqual(report["imported"], 0)
        self.assertEqual(report["duplicate_skipped"], 5)
        self.assertEqual(report["rejected"], 0)
        conn = sqlite3.connect(self.db)
        try:
            count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 5)

    def test_invalid_rows_rejected_and_counts_conserved(self):
        report, ok = import_batch(ROOT / "batches" / "batch-003-invalid", self.db)
        self.assertTrue(ok)
        self.assertEqual(report["input"], 4)
        self.assertEqual(report["imported"], 2)
        self.assertEqual(report["rejected"], 2)
        self.assertEqual(report["duplicate_skipped"], 0)
        self.assertEqual(
            report["input"],
            report["imported"] + report["duplicate_skipped"] + report["rejected"],
        )

    def test_fatal_batch_rolls_back_atomically(self):
        bad_dir = self.root / "bad-batch"
        bad_dir.mkdir()
        (bad_dir / "a.csv").write_text(
            "account,amount,currency,occurred_at,description\n"
            "acct-1,1.00,USD,2026-02-01T00:00:00+00:00,ok\n",
            encoding="utf-8",
        )
        (bad_dir / "b.json").write_text("{not valid json", encoding="utf-8")
        report_path = self.root / "failed.json"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "ledger_import",
                "import",
                "--source",
                str(bad_dir),
                "--db",
                str(self.db),
                "--report",
                str(report_path),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["imported"], 0)
        self.assertEqual(
            report["input"],
            report["imported"] + report["duplicate_skipped"] + report["rejected"],
        )
        conn_rows = 0
        if self.db.exists():
            conn = sqlite3.connect(self.db)
            try:
                conn_rows = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            finally:
                conn.close()
        self.assertEqual(conn_rows, 0)

    def test_legacy_db_sample_exists(self):
        self.assertTrue((ROOT / "legacy_db" / "ledger-legacy.sqlite").is_file())


if __name__ == "__main__":
    unittest.main()
