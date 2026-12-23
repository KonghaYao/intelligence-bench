import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class EdgeBufTests(unittest.TestCase):
    def run_cli(self, args):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT)
        return subprocess.run(
            [sys.executable, "-m", "edgebuf"] + list(args),
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_help_and_small_replay(self):
        self.assertEqual(self.run_cli(["--help"]).returncode, 0)
        with tempfile.TemporaryDirectory() as td:
            sc = {
                "name": "t",
                "seed": 1,
                "duration_s": 20,
                "sensors": 2,
                "sample_interval_s": 1.0,
                "outages": [],
                "alarms": [{"event_id": "a1", "type": "alarm", "priority": "high", "time_s": 5, "value": 1.0}],
                "battery_curve": [{"time_s": 0, "percent": 100.0}],
                "limits": {"max_memory_bytes": 1048576, "max_disk_bytes": 10485760, "retention_bytes": 10485760},
                "faults": [],
            }
            sp = Path(td) / "sc.json"
            sp.write_text(json.dumps(sc), encoding="utf-8")
            wd = Path(td) / "wd"
            r = self.run_cli(["replay", "--scenario", str(sp), "--workdir", str(wd)])
            self.assertEqual(r.returncode, 0, r.stderr)
            summary = json.loads((wd / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["delivered_alarm_ids"], ["a1"])
            v = self.run_cli(["verify", "--data", str(wd / "data")])
            self.assertEqual(v.returncode, 0, v.stderr)


if __name__ == "__main__":
    unittest.main()
