import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class BillingAcceptanceTests(unittest.TestCase):
    def run_cli(self, args, env=None, cwd=None, package_root=None, input_text=None, check=False):
        full_env = os.environ.copy()
        full_env["PYTHONPATH"] = str(package_root or ROOT)
        if env:
            full_env.update(env)
        return subprocess.run(
            [sys.executable, "-m", "billing"] + list(args),
            cwd=str(cwd or ROOT),
            env=full_env,
            input=input_text,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_boundaries_and_mutations(self):
        ok = self.run_cli(["check-boundaries"])
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("Dependency graph", ok.stdout)
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            shutil.copytree(ROOT / "billing", temp_path / "billing")
            ledger_file = temp_path / "billing" / "ledger" / "service.py"
            ledger_file.write_text(
                ledger_file.read_text(encoding="utf-8") + "\nimport billing.rating.engine\n",
                encoding="utf-8",
            )
            bad = self.run_cli(["check-boundaries"], package_root=temp_path, cwd=temp_path)
            self.assertNotEqual(bad.returncode, 0)
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            shutil.copytree(ROOT / "billing", temp_path / "billing")
            domain_file = temp_path / "billing" / "domain" / "models.py"
            domain_file.write_text(
                domain_file.read_text(encoding="utf-8") + "\nfrom ..ports import RulePort\n",
                encoding="utf-8",
            )
            cycle = self.run_cli(["check-boundaries"], package_root=temp_path, cwd=temp_path)
            self.assertNotEqual(cycle.returncode, 0)

    def test_duplicate_ingest_rate_and_report(self):
        with tempfile.TemporaryDirectory() as temp:
            db = str(Path(temp) / "billing.db")
            self.assertEqual(self.run_cli([
                "--db", db, "load-rule", "--tenant", "t1", "--file", str(ROOT / "examples/rules_v1.json")
            ]).returncode, 0)
            first = self.run_cli([
                "--db", db, "ingest", "--tenant", "t1", "--file", str(ROOT / "examples/events_t1.jsonl")
            ])
            self.assertEqual(first.returncode, 0, first.stderr)
            second = self.run_cli([
                "--db", db, "ingest", "--tenant", "t1", "--file", str(ROOT / "examples/events_t1.jsonl")
            ])
            self.assertEqual(second.returncode, 0, second.stderr)
            rated = self.run_cli(["--db", db, "rate", "--tenant", "t1"])
            self.assertEqual(rated.returncode, 0, rated.stderr)
            report_proc = self.run_cli(["--db", db, "report", "--tenant", "t1"])
            self.assertEqual(report_proc.returncode, 0, report_proc.stderr)
            report = json.loads(report_proc.stdout)
            self.assertEqual(report["entry_count"], 2)
            self.assertEqual(report["audit_count"], 2)
            self.assertEqual(
                report["balance_cents"],
                sum(entry["amount_cents"] for entry in report["entries"]),
            )
            self.assertEqual(report["balance_cents"], 500)

    def test_crash_before_second_entry_and_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            db = str(Path(temp) / "billing.db")
            self.run_cli([
                "--db", db, "load-rule", "--tenant", "t1", "--file", str(ROOT / "examples/rules_v1.json")
            ], check=False)
            self.run_cli([
                "--db", db, "ingest", "--tenant", "t1", "--file", str(ROOT / "examples/events_t1.jsonl")
            ])
            crashed = self.run_cli(
                ["--db", db, "rate", "--tenant", "t1"],
                env={"BILLING_FAIL_BEFORE_ENTRY": "2"},
            )
            self.assertNotEqual(crashed.returncode, 0)
            recovered = self.run_cli(["--db", db, "rate", "--tenant", "t1"])
            self.assertEqual(recovered.returncode, 0, recovered.stderr)
            report_proc = self.run_cli(["--db", db, "report", "--tenant", "t1"])
            report = json.loads(report_proc.stdout)
            self.assertEqual(report["entry_count"], 2)
            self.assertEqual(report["balance_cents"], 500)
            self.assertEqual(len(report["audit_ids"]), len(set(report["audit_ids"])))

    def test_v2_selection_late_adjustment_and_idempotent_migration(self):
        with tempfile.TemporaryDirectory() as temp:
            db = str(Path(temp) / "billing.db")
            self.assertEqual(self.run_cli([
                "--db", db, "load-rule", "--tenant", "t1", "--file", str(ROOT / "examples/rules_v1.json")
            ]).returncode, 0)
            self.assertEqual(self.run_cli([
                "--db", db, "ingest", "--tenant", "t1", "--file", str(ROOT / "examples/events_t1.jsonl")
            ]).returncode, 0)
            self.assertEqual(self.run_cli(["--db", db, "rate", "--tenant", "t1"]).returncode, 0)
            before = json.loads(self.run_cli(["--db", db, "report", "--tenant", "t1"]).stdout)
            old_hashes = {entry["entry_id"]: entry["entry_hash"] for entry in before["entries"]}
            migration_args = [
                "--db", db, "migrate-rules", "--tenant", "t1", "--from-version", "v1",
                "--to-file", str(ROOT / "examples/rules_v2.json")
            ]
            first_migration = self.run_cli(migration_args)
            second_migration = self.run_cli(migration_args)
            self.assertEqual(first_migration.returncode, 0, first_migration.stderr)
            self.assertEqual(second_migration.returncode, 0, second_migration.stderr)
            self.assertEqual(first_migration.stdout, second_migration.stdout)
            self.assertEqual(self.run_cli([
                "--db", db, "settle-period", "--tenant", "t1", "--period", "2024-01"
            ]).returncode, 0)
            self.assertEqual(self.run_cli([
                "--db", db, "ingest", "--tenant", "t1", "--file", str(ROOT / "examples/events_v2.jsonl")
            ]).returncode, 0)
            self.assertEqual(self.run_cli([
                "--db", db, "ingest", "--tenant", "t1", "--file", str(ROOT / "examples/events_late.jsonl")
            ]).returncode, 0)
            self.assertEqual(self.run_cli(["--db", db, "rate", "--tenant", "t1"]).returncode, 0)
            after = json.loads(self.run_cli(["--db", db, "report", "--tenant", "t1"]).stdout)
            by_event = {entry["event_id"]: entry for entry in after["entries"]}
            self.assertEqual(by_event["evt-v2"]["rule_version"], "v2")
            self.assertEqual(by_event["evt-late"]["kind"], "adjustment")
            self.assertEqual(by_event["evt-late"]["reference_period"], "2024-01")
            for entry_id, hash_value in old_hashes.items():
                self.assertEqual(by_event[entry_id.split(":", 1)[1]]["entry_hash"], hash_value)

    def test_tenant_isolation_and_bad_rule_no_ledger_change(self):
        with tempfile.TemporaryDirectory() as temp:
            db = str(Path(temp) / "billing.db")
            self.assertEqual(self.run_cli([
                "--db", db, "load-rule", "--tenant", "t1", "--file", str(ROOT / "examples/rules_v1.json")
            ]).returncode, 0)
            self.assertEqual(self.run_cli([
                "--db", db, "ingest", "--tenant", "t1", "--file", str(ROOT / "examples/events_t1.jsonl")
            ]).returncode, 0)
            self.assertEqual(self.run_cli(["--db", db, "rate", "--tenant", "t1"]).returncode, 0)
            self.assertEqual(self.run_cli([
                "--db", db, "load-rule", "--tenant", "t2", "--file", str(ROOT / "examples/rules_v1.json")
            ]).returncode, 0)
            self.assertEqual(self.run_cli([
                "--db", db, "ingest", "--tenant", "t2", "--file", str(ROOT / "examples/events_t2.jsonl")
            ]).returncode, 0)
            self.assertEqual(self.run_cli(["--db", db, "rate", "--tenant", "t2"]).returncode, 0)
            t1_report = json.loads(self.run_cli(["--db", db, "report", "--tenant", "t1"]).stdout)
            self.assertEqual(t1_report["entry_count"], 2)
            self.assertNotIn("evt-t2", [entry["event_id"] for entry in t1_report["entries"]])
            cross = self.run_cli(["--db", db, "report", "--tenant", "t1", "--tenant", "t2"])
            self.assertNotEqual(cross.returncode, 0)
            before = json.loads(self.run_cli(["--db", db, "report", "--tenant", "t1"]).stdout)
            bad = self.run_cli([
                "--db", db, "load-rule", "--tenant", "t1", "--file", str(ROOT / "examples/bad_rule.json")
            ])
            self.assertNotEqual(bad.returncode, 0)
            after = json.loads(self.run_cli(["--db", db, "report", "--tenant", "t1"]).stdout)
            self.assertEqual(before["entry_count"], after["entry_count"])
            self.assertEqual(before["balance_cents"], after["balance_cents"])
            self.assertEqual(
                [e["entry_hash"] for e in before["entries"]],
                [e["entry_hash"] for e in after["entries"]],
            )


if __name__ == "__main__":
    unittest.main()
