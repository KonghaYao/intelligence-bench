import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SyncNoteTests(unittest.TestCase):
    def run_cli(self, args):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT)
        return subprocess.run(
            [sys.executable, "-m", "syncnote"] + list(args),
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_help_and_replay_verify(self):
        self.assertEqual(self.run_cli(["--help"]).returncode, 0)
        with tempfile.TemporaryDirectory() as td:
            scenario = {
                "name": "t",
                "protocol": "v2",
                "clients": [{"id": "A", "protocol": "v2"}, {"id": "B", "protocol": "v2"}],
                "documents": [{"id": "d1"}],
                "steps": [
                    {"action": "edit", "t": 0, "client": "A", "doc": "d1", "path": "fields/x", "value": "v", "op_id": "o1"},
                    {"action": "sync", "t": 1, "client": "A", "doc": "d1"},
                    {"action": "sync", "t": 2, "client": "B", "doc": "d1"},
                ],
                "config": {"cooldown_seconds": 1},
            }
            sp = Path(td) / "sc.json"
            sp.write_text(json.dumps(scenario), encoding="utf-8")
            wd = Path(td) / "wd"
            r = self.run_cli(["replay", "--scenario", str(sp), "--workdir", str(wd)])
            self.assertEqual(r.returncode, 0, r.stderr)
            summary = json.loads((wd / "summary.json").read_text(encoding="utf-8"))
            self.assertGreater(summary["transfer_bytes"], 0)
            self.assertEqual(len(set(summary["convergence_hashes"].values())), 1)
            v = self.run_cli(["verify", "--store", str(wd / "store")])
            self.assertEqual(v.returncode, 0, v.stderr)


if __name__ == "__main__":
    unittest.main()
