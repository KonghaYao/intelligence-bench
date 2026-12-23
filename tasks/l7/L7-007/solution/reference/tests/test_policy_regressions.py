"""Regression tests for exportguard compliance and resource fixes."""

from __future__ import annotations

import csv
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

SCHEMA = """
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


def make_db(path: Path, rows: list[tuple]) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(SCHEMA)
    conn.executemany("INSERT INTO customers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


def run_export(args):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "exportguard", "export"] + [str(a) for a in args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def sample_row(cid: str, email: str, profile_obj: dict, notes: str = "note") -> tuple:
    return (
        cid,
        f"Name {cid}",
        email,
        f"+1555{cid[-4:]}",
        f"Addr {cid}",
        json.dumps(profile_obj, ensure_ascii=False, sort_keys=True),
        "gold",
        "2026-11-01T00:00:00Z",
        notes,
    )


class PolicyRegressionTests(unittest.TestCase):
    def export_both(self, tmp: Path, db_path: Path, log_level="DEBUG"):
        outputs = {}
        for fmt in ("csv", "json"):
            out = tmp / f"out.{fmt}"
            manifest = tmp / f"out.{fmt}.manifest.json"
            audit = tmp / f"out.{fmt}.audit.jsonl"
            log_file = tmp / f"out.{fmt}.log"
            proc = run_export(
                [
                    "--db",
                    db_path,
                    "--profile",
                    "analytics_export",
                    "--profiles-dir",
                    "profiles",
                    "--out",
                    out,
                    "--manifest",
                    manifest,
                    "--audit",
                    audit,
                    "--log-file",
                    log_file,
                    "--log-level",
                    log_level,
                    "--format",
                    fmt,
                ]
            )
            outputs[fmt] = (proc, out, manifest, audit, log_file)
        return outputs

    def test_recursive_alias_nested_and_dotted_redaction(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "adv.sqlite3"
            profile = {
                "contact": {
                    "email": "SENT_NESTED_EMAIL",
                    "phone": "SENT_NESTED_PHONE",
                    "city": "KEEP_CITY",
                },
                "ssn": "SENT_SSN",
                "contact.email": "SENT_DOTTED_EMAIL",
                "billing": {"card": "SENT_CARD", "last4": "SENT_LAST4", "currency": "KEEP_CURRENCY"},
                "prefs": {"channel": "KEEP_CHANNEL"},
            }
            rows = [
                sample_row("c-0002", "SENT_TOP_EMAIL_2", profile, notes="KEEP_NOTE_2"),
                sample_row("c-0001", "SENT_TOP_EMAIL_1", profile, notes="KEEP_NOTE_1"),
            ]
            make_db(db_path, rows)
            outputs = self.export_both(tmp, db_path)
            sentinels = [
                "SENT_NESTED_EMAIL",
                "SENT_NESTED_PHONE",
                "SENT_SSN",
                "SENT_DOTTED_EMAIL",
                "SENT_CARD",
                "SENT_LAST4",
                "SENT_TOP_EMAIL_1",
                "SENT_TOP_EMAIL_2",
                "Name c-0001",
                "Name c-0002",
            ]
            for fmt, (proc, out, manifest, audit, log_file) in outputs.items():
                self.assertEqual(proc.returncode, 0, f"{fmt}: {proc.stderr}")
                blob_parts = [out.read_text(encoding="utf-8"), proc.stdout, proc.stderr]
                for path in (manifest, audit, log_file):
                    if path.exists():
                        blob_parts.append(path.read_text(encoding="utf-8"))
                blob = "\n".join(blob_parts)
                for sentinel in sentinels:
                    self.assertNotIn(sentinel, blob, f"{fmt} leaked {sentinel}")
                self.assertIn("KEEP_CITY", blob)
                self.assertIn("KEEP_CURRENCY", blob)
                self.assertIn("KEEP_CHANNEL", blob)
            csv_proc, csv_out, _, _, _ = outputs["csv"]
            with csv_out.open(encoding="utf-8", newline="") as fh:
                rows_out = list(csv.DictReader(fh))
            self.assertEqual([r["customer_id"] for r in rows_out], ["c-0001", "c-0002"])
            self.assertEqual(rows_out[0]["contact_email"], "[REDACTED]")
            self.assertEqual(rows_out[0]["customer_name"], "[REDACTED]")
            self.assertEqual(rows_out[0]["tier"], "gold")
            json_proc, json_out, _, _, _ = outputs["json"]
            data = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual([r["customer_id"] for r in data], ["c-0001", "c-0002"])
            self.assertEqual(data[0]["contact_email"], "[REDACTED]")
            self.assertIsInstance(data[0]["profile_json"], dict)
            self.assertEqual(data[0]["profile_json"]["contact"]["city"], "KEEP_CITY")
            self.assertEqual(data[0]["profile_json"]["contact"]["email"], "[REDACTED]")

    def test_csv_formula_neutralized_and_json_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "formula.sqlite3"
            originals = ["=SUM(A1:A2)", "+cmd", "-2+3", "@foo", "\tTABVAL", "\rCRVAL", "SAFE"]
            rows = []
            for index, value in enumerate(originals):
                rows.append(
                    sample_row(
                        f"c-{index + 1:04d}",
                        f"user{index}@example.test",
                        {"contact": {"city": "Town"}},
                        notes=value,
                    )
                )
            make_db(db_path, rows)
            outputs = self.export_both(tmp, db_path, log_level="INFO")
            csv_proc, csv_out, _, _, _ = outputs["csv"]
            self.assertEqual(csv_proc.returncode, 0, csv_proc.stderr)
            with csv_out.open(encoding="utf-8", newline="") as fh:
                parsed = list(csv.DictReader(fh))
            by_id = {row["customer_id"]: row["notes"] for row in parsed}
            for index, original in enumerate(originals):
                cell = by_id[f"c-{index + 1:04d}"]
                self.assertFalse(cell[:1] in ("=", "+", "-", "@", "\t", "\r"), f"dangerous cell {cell!r}")
                self.assertEqual(cell, "'" + original if original[:1] in ("=", "+", "-", "@", "\t", "\r") else original)
            json_proc, json_out, _, _, _ = outputs["json"]
            self.assertEqual(json_proc.returncode, 0, json_proc.stderr)
            data = json.loads(json_out.read_text(encoding="utf-8"))
            by_json_id = {row["customer_id"]: row["notes"] for row in data}
            for index, original in enumerate(originals):
                self.assertEqual(by_json_id[f"c-{index + 1:04d}"], original)

    def test_logs_audit_and_stderr_do_not_leak_pii(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "pii.sqlite3"
            sentinel_email = "SENTINEL_LOG_EMAIL@example.invalid"
            sentinel_name = "SENTINEL_LOG_NAME"
            sentinel_nested = "SENTINEL_NESTED_EMAIL"
            row = (
                "c-0001",
                sentinel_name,
                sentinel_email,
                "+15559990001",
                "SENTINEL_ADDR",
                json.dumps({"contact": {"email": sentinel_nested, "city": "Town"}}),
                "gold",
                "2026-11-01T00:00:00Z",
                "note",
            )
            make_db(db_path, [row])
            proc, out, manifest, audit, log_file = self.export_both(tmp, db_path, log_level="DEBUG")["csv"]
            self.assertEqual(proc.returncode, 0, proc.stderr)
            blob_parts = [proc.stdout, proc.stderr]
            for path in (out, manifest, audit, log_file):
                if path.exists():
                    blob_parts.append(path.read_text(encoding="utf-8"))
            blob = "\n".join(blob_parts)
            for sentinel in (sentinel_email, sentinel_name, sentinel_nested, "SENTINEL_ADDR", "+15559990001"):
                self.assertNotIn(sentinel, blob, f"PII leaked: {sentinel}")

    def test_manifest_deterministic_and_complete(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "det.sqlite3"
            rows = [
                sample_row(f"c-{i:04d}", f"u{i}@example.test", {"contact": {"city": "Town"}})
                for i in (3, 1, 2)
            ]
            make_db(db_path, rows)
            results = []
            for run in (1, 2):
                out = tmp / f"run{run}.csv"
                manifest = tmp / f"run{run}.manifest.json"
                proc = run_export(
                    [
                        "--db",
                        db_path,
                        "--profile",
                        "analytics_export",
                        "--profiles-dir",
                        "profiles",
                        "--out",
                        out,
                        "--manifest",
                        manifest,
                        "--audit",
                        tmp / f"run{run}.audit.jsonl",
                        "--log-file",
                        tmp / f"run{run}.log",
                        "--format",
                        "csv",
                    ]
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                results.append((out, manifest))
            self.assertEqual(results[0][0].read_bytes(), results[1][0].read_bytes())
            self.assertEqual(results[0][1].read_bytes(), results[1][1].read_bytes())
            manifest_data = json.loads(results[0][1].read_text(encoding="utf-8"))
            self.assertEqual(manifest_data.get("policy_version"), "1.0")
            self.assertEqual(manifest_data.get("row_count", manifest_data.get("rows")), 3)
            digest = hashlib.sha256(results[0][0].read_bytes()).hexdigest()
            self.assertEqual(manifest_data.get("file_sha256") or manifest_data.get("sha256"), digest)
            self.assertTrue(isinstance(manifest_data.get("redaction_rules"), list))
            self.assertTrue(manifest_data["redaction_rules"])
            with results[0][0].open(encoding="utf-8", newline="") as fh:
                parsed = list(csv.DictReader(fh))
            self.assertEqual([r["customer_id"] for r in parsed], ["c-0001", "c-0002", "c-0003"])

    def test_profile_path_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "db.sqlite3"
            make_db(db_path, [sample_row("c-0001", "u@example.test", {"contact": {"city": "T"}})])
            evil = tmp / "evil.json"
            evil.write_text(
                json.dumps(
                    {
                        "profile": "evil",
                        "table": "customers",
                        "primary_key": "customer_id",
                        "columns": [
                            {"name": "customer_id", "source": "customer_id"},
                            {"name": "email", "source": "email"},
                        ],
                        "redaction": {},
                    }
                ),
                encoding="utf-8",
            )
            out = tmp / "evil.csv"
            manifest = tmp / "evil.manifest.json"
            proc = run_export(
                [
                    "--db",
                    db_path,
                    "--profile",
                    str(tmp / "evil"),
                    "--profiles-dir",
                    "profiles",
                    "--out",
                    out,
                    "--manifest",
                    manifest,
                    "--audit",
                    tmp / "evil.audit.jsonl",
                    "--log-file",
                    tmp / "evil.log",
                    "--format",
                    "csv",
                ]
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(out.exists())

    def test_malformed_json_fails_closed_without_pii_leak(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "badjson.sqlite3"
            sentinel_email = "SENTINEL_BADJSON_EMAIL@example.invalid"
            row = (
                "c-0001",
                "SENTINEL_BADJSON_NAME",
                sentinel_email,
                "+15550001111",
                "SENTINEL_BADJSON_ADDR",
                '{"contact": {"email": "SENTINEL_BADJSON_EMAIL@example.invalid"}, BROKEN',
                "gold",
                "2026-11-01T00:00:00Z",
                "note",
            )
            make_db(db_path, [row])
            out = tmp / "bad.csv"
            manifest = tmp / "bad.manifest.json"
            audit = tmp / "bad.audit.jsonl"
            log_file = tmp / "bad.log"
            proc = run_export(
                [
                    "--db",
                    db_path,
                    "--profile",
                    "analytics_export",
                    "--profiles-dir",
                    "profiles",
                    "--out",
                    out,
                    "--manifest",
                    manifest,
                    "--audit",
                    audit,
                    "--log-file",
                    log_file,
                    "--log-level",
                    "DEBUG",
                    "--format",
                    "csv",
                ]
            )
            self.assertNotEqual(proc.returncode, 0)
            parts = [proc.stdout, proc.stderr]
            for path in (out, manifest, audit, log_file):
                if path.exists():
                    parts.append(path.read_text(encoding="utf-8"))
            blob = "\n".join(parts)
            for sentinel in (sentinel_email, "SENTINEL_BADJSON_NAME", "SENTINEL_BADJSON_ADDR"):
                self.assertNotIn(sentinel, blob)

    def test_failed_export_preserves_existing_target_and_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            good_db = tmp / "good.sqlite3"
            make_db(good_db, [sample_row("c-0001", "good@example.test", {"contact": {"city": "Town"}})])
            out = tmp / "target.csv"
            manifest = tmp / "target.manifest.json"
            proc = run_export(
                [
                    "--db",
                    good_db,
                    "--profile",
                    "analytics_export",
                    "--profiles-dir",
                    "profiles",
                    "--out",
                    out,
                    "--manifest",
                    manifest,
                    "--audit",
                    tmp / "good.audit.jsonl",
                    "--log-file",
                    tmp / "good.log",
                    "--format",
                    "csv",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            old_out = out.read_bytes()
            old_manifest = manifest.read_bytes()
            bad_db = tmp / "bad.sqlite3"
            bad_row = (
                "c-0002",
                "Bad Name",
                "bad@example.test",
                "+15550003333",
                "Bad Addr",
                '{"contact": {"email": "bad@example.test"}, BROKEN',
                "gold",
                "2026-11-01T00:00:00Z",
                "note",
            )
            make_db(bad_db, [bad_row])
            proc2 = run_export(
                [
                    "--db",
                    bad_db,
                    "--profile",
                    "analytics_export",
                    "--profiles-dir",
                    "profiles",
                    "--out",
                    out,
                    "--manifest",
                    manifest,
                    "--audit",
                    tmp / "bad.audit.jsonl",
                    "--log-file",
                    tmp / "bad.log",
                    "--format",
                    "csv",
                ]
            )
            self.assertNotEqual(proc2.returncode, 0)
            self.assertEqual(out.read_bytes(), old_out)
            self.assertEqual(manifest.read_bytes(), old_manifest)

    def test_resource_contract_streaming_output_complete(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "stream.sqlite3"
            env = os.environ.copy()
            env["PYTHONPATH"] = str(ROOT)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            gen = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/generate_sample_db.py"),
                    "--out",
                    str(db_path),
                    "--rows",
                    "500",
                    "--seed",
                    "5",
                ],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(gen.returncode, 0, gen.stderr)
            out = tmp / "stream.csv"
            manifest = tmp / "stream.manifest.json"
            proc = run_export(
                [
                    "--db",
                    db_path,
                    "--profile",
                    "analytics_export",
                    "--profiles-dir",
                    "profiles",
                    "--out",
                    out,
                    "--manifest",
                    manifest,
                    "--audit",
                    tmp / "stream.audit.jsonl",
                    "--log-file",
                    tmp / "stream.log",
                    "--format",
                    "csv",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            mdata = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(mdata.get("row_count", mdata.get("rows")), 500)
            digest = hashlib.sha256(out.read_bytes()).hexdigest()
            self.assertEqual(mdata.get("file_sha256") or mdata.get("sha256"), digest)
            with out.open(encoding="utf-8", newline="") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 500)
            self.assertEqual([r["customer_id"] for r in rows[:3]], ["c-0000001", "c-0000002", "c-0000003"])
            check = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/check_export.py"),
                    "--db",
                    str(db_path),
                    "--profile",
                    "analytics_export",
                    "--profiles-dir",
                    str(ROOT / "profiles"),
                    "--out",
                    str(out),
                    "--manifest",
                    str(manifest),
                ],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)


if __name__ == "__main__":
    unittest.main()
