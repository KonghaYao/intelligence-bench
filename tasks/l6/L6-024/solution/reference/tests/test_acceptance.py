import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_cli(args, env=None):
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "ledgerfix"] + list(args),
        cwd=str(ROOT),
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def append_line(path, value):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(value + "\n")


def event_line(**kwargs):
    return json.dumps(kwargs, sort_keys=True)


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ledgerfix-test-"))
        self.events = self.tmp / "events"
        self.events.mkdir()
        self.db = self.tmp / "ledger.db"
        self.outbox = self.tmp / "outbox.jsonl"
        self.orders = self.events / "orders.jsonl"
        self.payments = self.events / "payments.jsonl"
        self.orders.write_text("", encoding="utf-8")
        self.payments.write_text("", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cmd(self, name):
        return run_cli([name, "--db", str(self.db), "--events", str(self.events), "--outbox", str(self.outbox)])

    def status(self):
        result = run_cli(["status", "--db", str(self.db), "--json"])
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def verify(self):
        return run_cli(["verify", "--db", str(self.db), "--events", str(self.events), "--outbox", str(self.outbox), "--json"])

    def test_batches_dedup_and_repeat(self):
        append_line(self.orders, event_line(event_id="e1", kind="order_created", order_id="O1", occurred_at=1, amount_cents=1000))
        append_line(self.orders, event_line(event_id="e2", kind="order_created", order_id="O2", occurred_at=2, amount_cents=800))
        append_line(self.orders, event_line(event_id="e3", kind="order_created", order_id="O3", occurred_at=3, amount_cents=500))
        append_line(self.payments, event_line(event_id="p1", kind="payment_succeeded", order_id="O1", occurred_at=4, amount_cents=1000, payment_id="P1"))
        append_line(self.payments, event_line(event_id="p2", kind="payment_succeeded", order_id="O2", occurred_at=5, amount_cents=300, payment_id="P2"))
        append_line(self.payments, event_line(event_id="p3", kind="payment_succeeded", order_id="O2", occurred_at=6, amount_cents=300, payment_id="P3"))
        append_line(self.payments, event_line(event_id="p2", kind="payment_succeeded", order_id="O2", occurred_at=5, amount_cents=300, payment_id="P2"))
        append_line(self.payments, event_line(event_id="p4", kind="payment_succeeded", order_id="O4", occurred_at=7, amount_cents=400, payment_id="P4"))
        append_line(self.payments, "not-json")
        self.assertEqual(self.cmd("run").returncode, 0)
        self.assertEqual(self.verify().returncode, 0)
        data = self.status()
        self.assertEqual((data["matched"], data["underpaid"], data["orphan"], data["quarantine"]), (1, 1, 1, 1))
        ids = [json.loads(x)["action_id"] for x in self.outbox.read_text().splitlines() if x.strip()]
        self.assertEqual(len(ids), len(set(ids)))
        append_line(self.orders, event_line(event_id="e4", kind="order_created", order_id="O4", occurred_at=8, amount_cents=400))
        append_line(self.payments, event_line(event_id="p5", kind="payment_succeeded", order_id="O2", occurred_at=9, amount_cents=200, payment_id="P5"))
        append_line(self.payments, event_line(event_id="p6", kind="payment_succeeded", order_id="O4", occurred_at=10, amount_cents=400, payment_id="P6"))
        append_line(self.payments, event_line(event_id="p3", kind="payment_succeeded", order_id="O2", occurred_at=6, amount_cents=300, payment_id="P3"))
        self.assertEqual(self.cmd("run").returncode, 0)
        data = self.status()
        self.assertEqual((data["matched"], data["underpaid"], data["orphan"]), (3, 0, 0))
        before = self.outbox.read_text()
        self.assertEqual(self.cmd("run").returncode, 0)
        self.assertEqual(before, self.outbox.read_text())
        self.assertEqual(self.status()["quarantine"], 1)
        self.assertEqual(self.verify().returncode, 0)

    def test_fault_boundaries(self):
        append_line(self.orders, event_line(event_id="e5", kind="order_created", order_id="O5", occurred_at=1, amount_cents=500))
        append_line(self.payments, event_line(event_id="p5a", kind="payment_succeeded", order_id="O5", occurred_at=2, amount_cents=200, payment_id="P5A"))
        result = run_cli(
            ["run", "--db", str(self.db), "--events", str(self.events), "--outbox", str(self.outbox)],
            env={"LEDGERFIX_FAULT": "after_state_before_outbox"},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.cmd("repair").returncode, 0)
        records = [json.loads(x) for x in self.outbox.read_text().splitlines() if x.strip()]
        self.assertEqual(len([x for x in records if x["order_id"] == "O5"]), 1)
        self.assertEqual(self.verify().returncode, 0)
        append_line(self.payments, event_line(event_id="p5b", kind="payment_succeeded", order_id="O5", occurred_at=3, amount_cents=300, payment_id="P5B"))
        result = run_cli(
            ["run", "--db", str(self.db), "--events", str(self.events), "--outbox", str(self.outbox)],
            env={"LEDGERFIX_FAULT": "after_outbox_before_checkpoint"},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.cmd("run").returncode, 0)
        ids = [json.loads(x)["action_id"] for x in self.outbox.read_text().splitlines() if x.strip()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(self.verify().returncode, 0)

    def test_projection_checkpoint_repair(self):
        append_line(self.orders, event_line(event_id="e1", kind="order_created", order_id="O1", occurred_at=1, amount_cents=100))
        append_line(self.payments, event_line(event_id="p1", kind="payment_succeeded", order_id="O1", occurred_at=2, amount_cents=100, payment_id="P1"))
        append_line(self.payments, "broken")
        self.assertEqual(self.cmd("run").returncode, 0)
        os.unlink(str(self.db) + ".checkpoint.json")
        Path(str(self.db) + ".projection.json").write_text("{bad", encoding="utf-8")
        self.assertNotEqual(self.verify().returncode, 0)
        self.assertEqual(self.cmd("repair").returncode, 0)
        self.assertEqual(self.verify().returncode, 0)
        self.assertEqual(self.status()["quarantine"], 1)

    def test_conflict_and_negative_quarantine(self):
        append_line(self.orders, event_line(event_id="e1", kind="order_created", order_id="O1", occurred_at=1, amount_cents=1000))
        append_line(self.payments, event_line(event_id="p1", kind="payment_succeeded", order_id="O1", occurred_at=2, amount_cents=1000, payment_id="P1"))
        self.assertEqual(self.cmd("run").returncode, 0)
        append_line(self.payments, event_line(event_id="p1-bad", kind="payment_succeeded", order_id="O1", occurred_at=3, amount_cents=999, payment_id="P1"))
        append_line(self.payments, event_line(event_id="neg", kind="payment_succeeded", order_id="O1", occurred_at=4, amount_cents=-5, payment_id="PNEG"))
        self.assertEqual(self.cmd("run").returncode, 0)
        data = self.status()
        self.assertEqual(data["conflicts"], 1)
        self.assertEqual(len(data["quarantine_details"]), 1)
        before = self.outbox.read_text()
        self.assertEqual(self.cmd("run").returncode, 0)
        self.assertEqual(self.status()["conflicts"], 1)
        self.assertEqual(before, self.outbox.read_text())
        self.assertEqual(self.verify().returncode, 0)

    def test_reverse_file_order_same_actions(self):
        lines_orders = [
            event_line(event_id="e1", kind="order_created", order_id="O1", occurred_at=1, amount_cents=100),
            event_line(event_id="e2", kind="order_created", order_id="O2", occurred_at=2, amount_cents=200),
        ]
        lines_payments = [
            event_line(event_id="p1", kind="payment_succeeded", order_id="O1", occurred_at=3, amount_cents=100, payment_id="P1"),
            event_line(event_id="p2", kind="payment_succeeded", order_id="O2", occurred_at=4, amount_cents=100, payment_id="P2"),
            event_line(event_id="p3", kind="payment_succeeded", order_id="OX", occurred_at=5, amount_cents=50, payment_id="P3"),
        ]
        self.orders.write_text("\n".join(lines_orders) + "\n", encoding="utf-8")
        self.payments.write_text("\n".join(lines_payments) + "\n", encoding="utf-8")
        self.assertEqual(self.cmd("run").returncode, 0)
        first_ids = sorted(json.loads(x)["action_id"] for x in self.outbox.read_text().splitlines() if x.strip())
        first_counts = self.status()["counts"]
        tmp2 = Path(tempfile.mkdtemp(prefix="ledgerfix-rev-"))
        try:
            ev2 = tmp2 / "events"
            ev2.mkdir()
            (ev2 / "orders.jsonl").write_text("\n".join(reversed(lines_orders)) + "\n", encoding="utf-8")
            (ev2 / "payments.jsonl").write_text("\n".join(reversed(lines_payments)) + "\n", encoding="utf-8")
            db2 = tmp2 / "db"
            out2 = tmp2 / "outbox"
            result = run_cli(["run", "--db", str(db2), "--events", str(ev2), "--outbox", str(out2)])
            self.assertEqual(result.returncode, 0, result.stderr)
            ids2 = sorted(json.loads(x)["action_id"] for x in out2.read_text().splitlines() if x.strip())
            status_result = run_cli(["status", "--db", str(db2), "--json"])
            counts2 = json.loads(status_result.stdout)["counts"]
            self.assertEqual(first_counts, counts2)
            self.assertEqual(first_ids, ids2)
            verify_result = run_cli(["verify", "--db", str(db2), "--events", str(ev2), "--outbox", str(out2), "--json"])
            self.assertEqual(verify_result.returncode, 0, verify_result.stdout)
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)

    def test_v1_migrate_and_replay(self):
        db = self.tmp / "fixture.db"
        outbox = self.tmp / "fixture.outbox.jsonl"
        shutil.copyfile(str(ROOT / "fixtures" / "v1_ledgerfix.db"), str(db))
        shutil.copyfile(str(ROOT / "fixtures" / "outbox.jsonl"), str(outbox))
        events = str(ROOT / "fixtures" / "events")
        self.assertEqual(run_cli(["migrate", "--db", str(db)]).returncode, 0)
        self.assertEqual(json.loads(db.read_text())["schema_version"], 2)
        self.assertEqual(run_cli(["migrate", "--db", str(db)]).returncode, 0)
        self.assertEqual(run_cli(["replay", "--db", str(db), "--events", events, "--outbox", str(outbox)]).returncode, 0)
        result = run_cli(["verify", "--db", str(db), "--events", events, "--outbox", str(outbox), "--json"])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len([x for x in outbox.read_text().splitlines() if x.strip()]), 1)


if __name__ == "__main__":
    unittest.main()
