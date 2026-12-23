import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

REPLAY_KEYS = [
    "runs",
    "run_ids",
    "total_wall_seconds",
    "mean_wall_seconds",
    "timeouts",
    "retries",
    "failures",
    "cache_hits",
    "cache_misses",
    "cache_violations",
    "objective",
]


def run_cli(*args):
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "ciplan", *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def history_hashes():
    base = ROOT / "history"
    result = {}
    for path in sorted(p for p in base.rglob("*") if p.is_file()):
        result[str(path.relative_to(base))] = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
    return result


class CliTests(unittest.TestCase):
    def test_plan_contract(self):
        proc = run_cli("plan")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plan = json.loads(proc.stdout)
        for key in ("pipeline", "policy", "jobs", "order", "waves", "schedule", "summary"):
            self.assertIn(key, plan)
        ids = [job["id"] for job in plan["jobs"]]
        self.assertTrue(ids)
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(sorted(plan["order"]), sorted(ids))
        positions = {jid: idx for idx, jid in enumerate(plan["order"])}
        for job in plan["jobs"]:
            for dep in job["depends_on"]:
                self.assertIn(dep, positions)
                self.assertLess(positions[dep], positions[job["id"]])
        self.assertGreater(plan["policy"]["max_parallel"], 0)
        self.assertEqual(plan["summary"]["job_count"], len(ids))
        again = run_cli("plan")
        self.assertEqual(proc.stdout, again.stdout)

    def test_plan_out_file(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "plan.json"
            proc = run_cli("plan", "--out", str(out))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(out.read_text(encoding="utf-8")), json.loads(proc.stdout))

    def test_plan_synthetic_jobs_dir(self):
        with tempfile.TemporaryDirectory() as td:
            jobs_path = Path(td) / "custom.json"
            doc = {
                "pipeline": "synthetic",
                "jobs": [
                    {"id": "alpha", "suite": "core", "depends_on": [], "duration_sec": 30},
                    {"id": "beta", "suite": "core", "depends_on": ["alpha"], "duration_sec": 20},
                ],
            }
            jobs_path.write_text(json.dumps(doc), encoding="utf-8")
            proc = run_cli("plan", "--jobs", str(jobs_path))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            plan = json.loads(proc.stdout)
            self.assertEqual(plan["pipeline"], "synthetic")
            self.assertEqual([j["id"] for j in plan["jobs"]], ["alpha", "beta"])
            self.assertEqual(plan["order"], ["alpha", "beta"])
            schedule = {item["id"]: item for item in plan["schedule"]}
            self.assertLessEqual(schedule["alpha"]["end_sec"], schedule["beta"]["start_sec"])

    def test_replay_contract_and_history_read_only(self):
        before = history_hashes()
        proc = run_cli("replay", "history/")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        for key in REPLAY_KEYS:
            self.assertIn(key, data)
        event_files = sorted((ROOT / "history" / "events").glob("*.json"))
        self.assertEqual(data["runs"], len(event_files))
        self.assertEqual(len(data["run_ids"]), len(event_files))
        for key in (
            "runs",
            "timeouts",
            "retries",
            "failures",
            "cache_hits",
            "cache_misses",
            "cache_violations",
        ):
            self.assertGreaterEqual(data[key], 0)
        expected_objective = round(
            data["mean_wall_seconds"] + 20 * data["timeouts"] + 5 * data["retries"], 2
        )
        self.assertAlmostEqual(data["objective"], expected_objective, places=2)
        again = run_cli("replay", "history/")
        self.assertEqual(proc.stdout, again.stdout)
        after = history_hashes()
        self.assertEqual(before, after)

    def test_replay_out_file_and_synthetic_history(self):
        with tempfile.TemporaryDirectory() as td:
            events = Path(td) / "events"
            events.mkdir()
            event = {
                "run_id": "synthetic-run-1",
                "date": "2025-01-01",
                "runner_capacity": {"default": 4},
                "jobs": [
                    {
                        "id": "job-a",
                        "suite": "core",
                        "depends_on": [],
                        "base_duration_sec": 60,
                        "cache": {"enabled": True, "key_inputs": ["source_hash"], "restore_sec": 10},
                        "inputs": {"source_hash": "x1", "ci_timestamp": "t1"},
                        "failure": None,
                    }
                ],
            }
            (events / "run1.json").write_text(json.dumps(event), encoding="utf-8")
            out = Path(td) / "metrics.json"
            proc = run_cli("replay", td, "--out", str(out))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["runs"], 1)
            self.assertEqual(data["run_ids"], ["synthetic-run-1"])
            self.assertEqual(json.loads(out.read_text(encoding="utf-8")), data)


if __name__ == "__main__":
    unittest.main()
