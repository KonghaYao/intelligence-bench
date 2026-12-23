"""CLI compatibility tests for exportguard."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_module(args, cwd=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "exportguard"] + [str(a) for a in args],
        cwd=str(cwd or ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


class CliTests(unittest.TestCase):
    def test_help_exits_zero(self):
        proc = run_module(["--help"], cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("usage", proc.stdout.lower())

    def test_list_profiles_includes_analytics(self):
        proc = run_module(["list-profiles", "--profiles-dir", "profiles"], cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout.strip())
        self.assertIn("analytics_export", data["profiles"])

    def test_export_sample_db_csv_format(self):
        sample_db = ROOT / "data/sample.db"
        self.assertTrue(sample_db.is_file(), "data/sample.db missing; run baseline_setup.sh")
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = tmp / "export.csv"
            manifest = tmp / "export.manifest.json"
            audit = tmp / "export.audit.jsonl"
            log_file = tmp / "export.log"
            proc = run_module(
                [
                    "export",
                    "--db",
                    "data/sample.db",
                    "--profile",
                    "analytics_export",
                    "--profiles-dir",
                    "profiles",
                    "--out",
                    str(out),
                    "--manifest",
                    str(manifest),
                    "--audit",
                    str(audit),
                    "--log-file",
                    str(log_file),
                    "--format",
                    "csv",
                ],
                cwd=ROOT,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(out.is_file())
            with out.open(encoding="utf-8", newline="") as fh:
                rows = list(csv.reader(fh))
            profile = json.loads((ROOT / "profiles/analytics_export.json").read_text(encoding="utf-8"))
            expected_header = [col["name"] for col in profile["columns"]]
            self.assertEqual(rows[0], expected_header)
            self.assertEqual(len(rows), 41)
            for row in rows[1:]:
                record = dict(zip(expected_header, row))
                self.assertEqual(record["phone"], "[REDACTED]")
                self.assertEqual(record["address"], "[REDACTED]")
            manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
            rows_value = manifest_data.get("row_count", manifest_data.get("rows"))
            self.assertEqual(rows_value, 40)


if __name__ == "__main__":
    unittest.main()
