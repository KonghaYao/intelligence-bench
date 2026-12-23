"""Basic export, manifest and generator tests for exportguard."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from exportguard import config, profiles


def make_db(path: Path, rows: list[tuple]) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE customers (
            customer_id TEXT PRIMARY KEY,
            full_name TEXT NOT NULL,
            email TEXT NOT NULL,
            phone TEXT NOT NULL,
            address TEXT NOT NULL,
            profile_json TEXT NOT NULL,
            tier TEXT NOT NULL,
            created_at TEXT NOT NULL,
            notes TEXT NOT NULL
        );
        """
    )
    conn.executemany(
        "INSERT INTO customers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def run_export(args, cwd=ROOT):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "exportguard", "export"] + [str(a) for a in args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


class ExportBasicTests(unittest.TestCase):
    def test_config_defaults_and_profile_load(self):
        cfg = config.load_config(None)
        self.assertEqual(cfg["policy_version"], "1.0")
        self.assertEqual(cfg["resource_limits"]["max_rss_mib"], 256)
        profile = profiles.load_profile(str(ROOT / "profiles"), "analytics_export")
        self.assertEqual(profile["table"], "customers")
        self.assertIn("email", profile["redaction"]["sensitive_sources"])

    def test_export_csv_and_json_basic(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "data.sqlite3"
            profile_json = json.dumps(
                {
                    "contact": {"email": "hidden@example.test", "city": "KeepCity"},
                    "prefs": {"channel": "email"},
                }
            )
            rows = [
                (
                    "c-0002",
                    "Name Two",
                    "two@example.test",
                    "+15550000002",
                    "2 Street",
                    profile_json,
                    "gold",
                    "2026-11-02T00:00:00Z",
                    "hello",
                ),
                (
                    "c-0001",
                    "Name One",
                    "one@example.test",
                    "+15550000001",
                    "1 Street",
                    profile_json,
                    "silver",
                    "2026-11-01T00:00:00Z",
                    "world",
                ),
            ]
            make_db(db_path, rows)
            out_csv = tmp / "out.csv"
            manifest = tmp / "out.manifest.json"
            audit = tmp / "out.audit.jsonl"
            log_file = tmp / "out.log"
            proc = run_export(
                [
                    "--db",
                    db_path,
                    "--profile",
                    "analytics_export",
                    "--profiles-dir",
                    "profiles",
                    "--out",
                    out_csv,
                    "--manifest",
                    manifest,
                    "--audit",
                    audit,
                    "--log-file",
                    log_file,
                    "--format",
                    "csv",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(out_csv.is_file())
            mdata = json.loads(manifest.read_text(encoding="utf-8"))
            digest = hashlib.sha256(out_csv.read_bytes()).hexdigest()
            self.assertEqual(mdata.get("file_sha256") or mdata.get("sha256"), digest)
            self.assertEqual(mdata.get("row_count", mdata.get("rows")), 2)
            self.assertTrue(audit.is_file())
            lines = [json.loads(ln) for ln in audit.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertTrue(lines)

            out_json = tmp / "out.json"
            manifest2 = tmp / "out.json.manifest.json"
            proc2 = run_export(
                [
                    "--db",
                    db_path,
                    "--profile",
                    "analytics_export",
                    "--profiles-dir",
                    "profiles",
                    "--out",
                    out_json,
                    "--manifest",
                    manifest2,
                    "--audit",
                    tmp / "out2.audit.jsonl",
                    "--log-file",
                    tmp / "out2.log",
                    "--format",
                    "json",
                ]
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(len(data), 2)
            self.assertEqual(set(data[0].keys()), {col["name"] for col in profiles.load_profile(str(ROOT / "profiles"), "analytics_export")["columns"]})
            self.assertEqual(data[0]["phone"], "[REDACTED]")

    def test_generator_creates_deterministic_db(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = tmp / "gen.db"
            env = os.environ.copy()
            env["PYTHONPATH"] = str(ROOT)
            proc = subprocess.run(
                [sys.executable, str(ROOT / "tools/generate_sample_db.py"), "--out", str(out), "--rows", "5", "--seed", "3"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            conn = sqlite3.connect(str(out))
            try:
                count = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(count, 5)


if __name__ == "__main__":
    unittest.main()
