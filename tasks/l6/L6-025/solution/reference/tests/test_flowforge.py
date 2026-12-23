import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class FlowForgeTests(unittest.TestCase):
    def run_cli(self, args):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT)
        return subprocess.run(
            [sys.executable, "-m", "flowforge"] + list(args),
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_migrate_inspect_and_replay(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.sqlite"
            con = sqlite3.connect(str(state))
            con.execute(
                "CREATE TABLE jobs(order_id TEXT PRIMARY KEY, status TEXT, tenant_id TEXT, priority INTEGER, payload TEXT, attempts INTEGER, created_at REAL, updated_at REAL, available_at REAL)"
            )
            con.execute("CREATE TABLE schema_version(id INTEGER PRIMARY KEY, version INTEGER)")
            con.execute("INSERT INTO schema_version(id, version) VALUES (1, 1)")
            con.execute(
                "INSERT INTO jobs VALUES ('v1-a', 'pending', 't1', 10, '{}', 0, 0, 0, 0)"
            )
            con.execute(
                "INSERT INTO jobs VALUES ('v1-b', 'done', 't1', 10, '{}', 0, 0, 0, 0)"
            )
            con.commit()
            con.close()

            r1 = self.run_cli(["migrate", "--state", str(state), "--to", "2"])
            self.assertEqual(r1.returncode, 0, r1.stderr)
            r2 = self.run_cli(["migrate", "--state", str(state), "--to", "2"])
            self.assertEqual(r2.returncode, 0, r2.stderr)
            ins = self.run_cli(["inspect", "--state", str(state)])
            self.assertEqual(ins.returncode, 0, ins.stderr)
            info = json.loads(ins.stdout)
            self.assertEqual(info.get("schema_version"), 2)
            self.assertEqual(info.get("jobs_total"), 2)

            scenario = {
                "name": "smoke",
                "duration_ms": 1000,
                "lease_ms": 300,
                "workers": 2,
                "partitions": 2,
                "max_in_memory_ready": 10,
                "jobs": [
                    {"order_id": "o1", "tenant_id": "t1", "priority": 10},
                    {"order_id": "o2", "tenant_id": "t1", "priority": 10},
                ],
                "tenant_quotas": {"t1": 10},
                "tenants": {"t1": {"latency_ms": 5, "quota": 10}},
            }
            sp = Path(td) / "scenario.json"
            sp.write_text(json.dumps(scenario), encoding="utf-8")
            wd = Path(td) / "work"
            res = self.run_cli(["replay", "--scenario", str(sp), "--workdir", str(wd)])
            self.assertEqual(res.returncode, 0, res.stderr)
            summary = json.loads((wd / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["jobs_total"], 2)
            self.assertEqual(set(summary["sink_ids"]), {"o1", "o2"})
            self.assertEqual(summary["terminal_counts"].get("done"), 2)


if __name__ == "__main__":
    unittest.main()
