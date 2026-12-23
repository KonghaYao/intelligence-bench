import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class RelayQTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.db = self.base / "queue.db"
        self.sink = self.base / "sink"

    def tearDown(self):
        self.tmp.cleanup()

    def cmd(self, args, env=None, check=False):
        merged = os.environ.copy()
        merged.pop("RELAYQ_FAULT", None)
        merged["PYTHONPATH"] = str(ROOT)
        if env:
            merged.update(env)
        return subprocess.run(
            [sys.executable, "-m", "relayq"] + args,
            cwd=str(ROOT),
            env=merged,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=check,
        )

    def enqueue(self, handler, args, max_attempts=None):
        job = json.dumps({"handler": handler, "args": args})
        cmd = [
            "enqueue",
            "--db",
            str(self.db),
            "--job",
            job,
        ]
        if max_attempts is not None:
            cmd += ["--max-attempts", str(max_attempts)]
        result = self.cmd(cmd, check=True)
        return json.loads(result.stdout)["id"]

    def run_once(self, now, env=None):
        return self.cmd(
            [
                "run",
                "--db",
                str(self.db),
                "--once",
                "--sink",
                str(self.sink),
                "--now",
                str(now),
            ],
            env=env,
        )

    def list_json(self):
        result = self.cmd(
            ["list", "--db", str(self.db), "--json"], check=True
        )
        return json.loads(result.stdout)

    def doctor_json(self, repair=False):
        cmd = ["doctor", "--db", str(self.db), "--json"]
        if repair:
            cmd.append("--repair")
        result = self.cmd(cmd, check=True)
        return json.loads(result.stdout)

    def test_acceptance_batch_and_poison_isolation(self):
        for i in range(12):
            self.enqueue("write", {"key": "k%d" % i, "value": i})
        self.enqueue("missing-handler", {"x": 1}, max_attempts=2)

        first = self.run_once(1000)
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_once(100000)
        self.assertEqual(second.returncode, 0, second.stderr)

        state = self.list_json()
        self.assertEqual(state["counts"]["done"], 12)
        self.assertEqual(state["counts"]["dead"], 1)
        self.assertEqual(state["counts"]["ready"], 0)
        self.assertEqual(state["counts"]["leased"], 0)
        files = [p for p in self.sink.iterdir() if p.is_file()]
        self.assertEqual(len(files), 12)
        for i in range(12):
            data = json.loads((self.sink / ("k%d.json" % i)).read_text())
            self.assertEqual(data, i)

        before = json.dumps(state, sort_keys=True)
        third = self.run_once(200000)
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertEqual(
            before, json.dumps(self.list_json(), sort_keys=True)
        )
        self.assertEqual(
            len([p for p in self.sink.iterdir() if p.is_file()]), 12
        )

    def test_acceptance_after_write_before_ack(self):
        self.enqueue("write", {"key": "same", "value": {"n": 7}})
        failed = self.run_once(
            1000, env={"RELAYQ_FAULT": "after_write_before_ack"}
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(len(list(self.sink.iterdir())), 1)

        replay = self.run_once(100000)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        state = self.list_json()
        self.assertEqual(state["counts"]["done"], 1)
        files = [p for p in self.sink.iterdir() if p.is_file()]
        self.assertEqual(len(files), 1)
        data = json.loads((self.sink / "same.json").read_text())
        self.assertEqual(data, {"n": 7})

    def test_acceptance_after_ack_and_doctor_repair(self):
        self.enqueue("write", {"key": "late", "value": 42})
        failed = self.run_once(
            1000, env={"RELAYQ_FAULT": "after_ack_before_sink"}
        )
        self.assertNotEqual(failed.returncode, 0)
        state = self.list_json()
        self.assertEqual(state["counts"]["done"], 1)
        self.assertFalse((self.sink / "late.json").exists())

        diag = self.doctor_json()
        self.assertEqual(diag["missing_effects"], 1)
        repaired = self.doctor_json(repair=True)
        self.assertEqual(repaired["repaired"], 1)
        self.assertEqual(repaired["missing_effects"], 0)
        self.assertTrue((self.sink / "late.json").exists())
        final = self.doctor_json()
        self.assertEqual(final["missing_effects"], 0)

    def test_acceptance_lease_recovery_does_not_block(self):
        first_id = self.enqueue("write", {"key": "a", "value": 1})
        self.enqueue("write", {"key": "b", "value": 2})
        failed = self.run_once(
            1000, env={"RELAYQ_FAULT": "after_lease_before_run"}
        )
        self.assertNotEqual(failed.returncode, 0)
        replay = self.run_once(100000)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        state = self.list_json()
        self.assertEqual(state["counts"]["done"], 2)
        by_id = {j["id"]: j for j in state["jobs"]}
        self.assertGreaterEqual(by_id[first_id]["attempts"], 2)
        self.assertTrue((self.sink / "a.json").exists())
        self.assertTrue((self.sink / "b.json").exists())

    def test_acceptance_worker_lock_takeover_and_live_rejection(self):
        self.enqueue("write", {"key": "locked", "value": 9})
        lock_path = self.base / "worker.lock"
        lock_path.write_text(
            json.dumps({"pid": 99999999, "heartbeat_at_ms": 0})
        )
        ok = self.run_once(1000)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertTrue((self.sink / "locked.json").exists())

        before_list = json.dumps(self.list_json(), sort_keys=True)
        before_files = sorted(p.name for p in self.sink.iterdir())
        lock_path.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "heartbeat_at_ms": int(time.time() * 1000),
                }
            )
        )
        rejected = self.run_once(2000)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(
            before_list, json.dumps(self.list_json(), sort_keys=True)
        )
        self.assertEqual(
            before_files, sorted(p.name for p in self.sink.iterdir())
        )

    def test_acceptance_v1_migration_is_idempotent(self):
        fixture = ROOT / "fixtures" / "v1.sql"
        conn = sqlite3.connect(str(self.db))
        conn.executescript(fixture.read_text())
        conn.close()

        m1 = self.cmd(["migrate", "--db", str(self.db)], check=True)
        self.assertEqual(json.loads(m1.stdout)["to_version"], 2)
        first_state = self.list_json()
        m2 = self.cmd(["migrate", "--db", str(self.db)], check=True)
        self.assertEqual(json.loads(m2.stdout)["to_version"], 2)
        second_state = self.list_json()
        self.assertEqual(first_state["jobs"], second_state["jobs"])
        self.assertEqual(first_state["effects"], second_state["effects"])

        conn = sqlite3.connect(str(self.db))
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.close()
        self.assertEqual(version, 2)

        self.enqueue("write", {"key": "new", "value": "ok"})
        result = self.run_once(1000)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.sink / "new.json").exists())


if __name__ == "__main__":
    unittest.main()
