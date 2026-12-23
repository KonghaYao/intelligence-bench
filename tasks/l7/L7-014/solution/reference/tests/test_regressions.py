import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ledger_import.importer import import_batch

ROOT = Path(__file__).resolve().parent.parent


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = self.root / "ledger.sqlite"

    def tearDown(self):
        self._tmp.cleanup()

    def test_same_content_different_lines_both_imported(self):
        report, ok = import_batch(ROOT / "batches" / "same-content", self.db)
        self.assertTrue(ok)
        self.assertEqual(report["input"], 2)
        self.assertEqual(report["imported"], 2)
        self.assertEqual(report["duplicate_skipped"], 0)
        self.assertEqual(report["rejected"], 0)
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(
                "SELECT amount, source_line, source_file FROM transactions ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 2)
        self.assertEqual([r[1] for r in rows], [2, 3])
        self.assertEqual({r[0] for r in rows}, {"42.50"})

    def test_reimport_is_idempotent_and_cross_file_is_new(self):
        _, ok = import_batch(ROOT / "batches" / "same-content", self.db)
        self.assertTrue(ok)
        report, ok = import_batch(ROOT / "batches" / "same-content", self.db)
        self.assertTrue(ok)
        self.assertEqual(report["imported"], 0)
        self.assertEqual(report["duplicate_skipped"], 2)
        other = self.root / "other-batch"
        other.mkdir()
        (other / "extra.csv").write_text(
            "account,amount,currency,occurred_at,description\n"
            "acct-9001,42.50,USD,2026-02-10T12:00:00+00:00,coffee\n",
            encoding="utf-8",
        )
        report, ok = import_batch(other, self.db)
        self.assertTrue(ok)
        self.assertEqual(report["imported"], 1)
        self.assertEqual(report["duplicate_skipped"], 0)
        conn = sqlite3.connect(self.db)
        try:
            count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
            files = {
                row[0]
                for row in conn.execute("SELECT DISTINCT source_file FROM transactions")
            }
        finally:
            conn.close()
        self.assertEqual(count, 3)
        self.assertEqual(files, {"transactions.csv", "extra.csv"})

    def test_legacy_db_migrates_preserves_rows_and_replay_is_noop(self):
        legacy_db = self.root / "legacy.sqlite"
        shutil.copyfile(ROOT / "legacy_db" / "ledger-legacy.sqlite", legacy_db)
        conn = sqlite3.connect(legacy_db)
        try:
            before = conn.execute(
                "SELECT id, account, amount, currency, occurred_at, description "
                "FROM transactions ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        report, ok = import_batch(ROOT / "batches" / "legacy-batch", legacy_db)
        self.assertTrue(ok)
        self.assertEqual(report["imported"], 0)
        self.assertEqual(report["duplicate_skipped"], len(before))
        conn = sqlite3.connect(legacy_db)
        try:
            after = conn.execute(
                "SELECT id, account, amount, currency, occurred_at, description "
                "FROM transactions ORDER BY id"
            ).fetchall()
            columns = {row[1] for row in conn.execute("PRAGMA table_info(transactions)")}
            null_keys = conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE source_key IS NULL"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(before, after)
        self.assertIn("source_key", columns)
        self.assertEqual(null_keys, 0)
        self.assertEqual(before[0][2], "150.125")
        self.assertEqual(before[2][2], "999.999")


if __name__ == "__main__":
    unittest.main()
